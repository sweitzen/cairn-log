"""
cairn-log :: Unified 3-Tier Camera Viewing Direction Engine (`bearings.py`)
===========================================================================

Single shared camera-bearing resolver used by both static topographic map cards
(``cairn maps``) and the interactive HTML trip journal (``cairn journal``):
  1. Tier 1 (``exif``): ``EXIF:GPSImgDirection`` (GPS IFD tag 17) on JPEG/HEIC/TIFF.
  2. Tier 2 (``caption``): Explicit viewing-direction phrases in ``## Media``
     captions (including panoramic sweeps like ``"panning from WNW to NNE"``),
     protected by a capitalized proper-noun guard so place names such as
     ``"South Rim"`` or ``"West Fork"`` never trigger false compass bearings.
  3. Priority 3: Clean pin with no directional wedge.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
import re
from typing import Any

from PIL import ExifTags, Image

from cairn_log.core.media_io import ensure_heif_registered

COMPASS_16_DEG: dict[str, float] = {
    "n": 0.0,
    "north": 0.0,
    "nne": 22.5,
    "north-northeast": 22.5,
    "north northeast": 22.5,
    "northnortheast": 22.5,
    "ne": 45.0,
    "northeast": 45.0,
    "north-east": 45.0,
    "ene": 67.5,
    "east-northeast": 67.5,
    "east northeast": 67.5,
    "eastnortheast": 67.5,
    "e": 90.0,
    "east": 90.0,
    "ese": 112.5,
    "east-southeast": 112.5,
    "east southeast": 112.5,
    "eastsoutheast": 112.5,
    "se": 135.0,
    "southeast": 135.0,
    "south-east": 135.0,
    "sse": 157.5,
    "south-southeast": 157.5,
    "south southeast": 157.5,
    "southsoutheast": 157.5,
    "s": 180.0,
    "south": 180.0,
    "ssw": 202.5,
    "south-southwest": 202.5,
    "south southwest": 202.5,
    "southsouthwest": 202.5,
    "sw": 225.0,
    "southwest": 225.0,
    "south-west": 225.0,
    "wsw": 247.5,
    "west-southwest": 247.5,
    "west southwest": 247.5,
    "westsouthwest": 247.5,
    "w": 270.0,
    "west": 270.0,
    "wnw": 292.5,
    "west-northwest": 292.5,
    "west northwest": 292.5,
    "westnorthwest": 292.5,
    "nw": 315.0,
    "northwest": 315.0,
    "north-west": 315.0,
    "nnw": 337.5,
    "north-northwest": 337.5,
    "north northwest": 337.5,
    "northnorthwest": 337.5,
}

_LONG_DIRS = (
    r"north[-\s]?northeast|east[-\s]?northeast|east[-\s]?southeast|south[-\s]?southeast|"
    r"south[-\s]?southwest|west[-\s]?southwest|west[-\s]?northwest|north[-\s]?northwest|"
    r"north[-\s]?east|south[-\s]?east|south[-\s]?west|north[-\s]?west|"
    r"north(?:ward|erly)?|south(?:ward|erly)?|east(?:ward|erly)?|west(?:ward|erly)?"
)
_ABBR_DIRS = r"NNE|ENE|ESE|SSE|SSW|WSW|WNW|NNW|NE|SE|SW|NW|N|E|S|W"
_DIR_TOKEN = rf"(?:(?:{_LONG_DIRS})|(?-i:{_ABBR_DIRS}))"

_PROPER_NOUN_FOLLOW = (
    r"(?!\s+(?-i:Rim|Canyon|Fork|Trail|Camp|Spring|Creek|Point|Butte|Temple|Basin|"
    r"Gorge|Wall|Walls|Bench|Plateau|Kaibab|Bass|River|Rapid|Rapids|Ridge|Pass|Peak|"
    r"Mountain|Mesa|Side|Slope|Face|End|Entrance|Gate|Shore|Bank|Branch|Arm|Park))"
)

_VIEW_VERBS = (
    r"(?:looking|look|looks|facing|face|faces|viewing|view|views|gazing|gaze|"
    r"peering|peer|panning|pan|pans|sweeping|sweep|aimed|pointed|oriented|"
    r"glancing|angled|turned|turning|shot)"
)
_BRIDGE = (
    r"(?:\s+(?:back|down|up|out|across|over|toward|towards|to|into|along|slightly|"
    r"due|roughly|generally|directly|straight|steeply|almost|nearly|just|off|from|the|a|wide|panoramic)){0,4}"
)

CAPTION_SWEEP_RE = re.compile(
    rf"\b{_VIEW_VERBS}{_BRIDGE}\s+from\s+(?P<d1>{_DIR_TOKEN}){_PROPER_NOUN_FOLLOW}"
    rf"\s+(?:to|through|toward|towards|around\s+to)\s+(?P<d2>{_DIR_TOKEN}){_PROPER_NOUN_FOLLOW}\b",
    re.IGNORECASE,
)

CAPTION_SINGLE_DIR_RE = re.compile(
    rf"\b{_VIEW_VERBS}{_BRIDGE}\s+(?P<dir>{_DIR_TOKEN}){_PROPER_NOUN_FOLLOW}\b",
    re.IGNORECASE,
)

CAPTION_ADJECTIVE_VIEW_RE = re.compile(
    rf"\b(?P<dir>{_DIR_TOKEN}){_PROPER_NOUN_FOLLOW}(?:-facing)?\s+(?:view|vista|panorama|outlook|lookout|angle|perspective)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class BearingSample:
    """Single camera viewing direction sample (center azimuth + angular FOV sweep)."""

    bearing_deg: float
    sweep_deg: float = 36.0
    source: str = "exif"


def _token_to_degrees(token: str) -> float | None:
    """Convert a 16-wind compass word or abbreviation into degrees clockwise from North."""
    cleaned = re.sub(r"(?:ward|wards|erly)$", "", token.strip().lower())
    cleaned = re.sub(r"\s+", " ", cleaned)
    return COMPASS_16_DEG.get(cleaned)


def extract_exif_bearing(photo_path: Path) -> BearingSample | None:
    """Read ``EXIF:GPSImgDirection`` (GPS IFD tag 17) from ``photo_path`` when available."""
    ensure_heif_registered()
    try:
        with Image.open(photo_path) as img:
            exif = img.getexif()
            if not exif:
                return None
            gps_ifd = exif.get_ifd(ExifTags.IFD.GPSInfo)
            if not gps_ifd:
                return None
            raw_dir = gps_ifd.get(17)
            if raw_dir is None or isinstance(raw_dir, bool):
                return None
            if isinstance(raw_dir, tuple) and len(raw_dir) == 2:
                den = float(raw_dir[1])
                if den == 0.0 or not math.isfinite(den):
                    return None
                deg = float(raw_dir[0]) / den
            else:
                deg = float(raw_dir)
            if not math.isfinite(deg):
                return None
            return BearingSample(bearing_deg=deg % 360.0, sweep_deg=36.0, source="exif")
    except (OSError, ValueError, TypeError, ZeroDivisionError, OverflowError, AttributeError, Image.DecompressionBombError):
        return None


def parse_caption_bearings(caption: str | None) -> list[BearingSample]:
    """Extract explicit viewing-direction bearings from a ``## Media`` caption string."""
    if not caption:
        return []

    samples: list[BearingSample] = []
    used_spans: list[tuple[int, int]] = []

    for match in CAPTION_SWEEP_RE.finditer(caption):
        d1 = _token_to_degrees(match.group("d1"))
        d2 = _token_to_degrees(match.group("d2"))
        if d1 is not None and d2 is not None:
            delta = (d2 - d1 + 540.0) % 360.0 - 180.0
            center = (d1 + delta / 2.0) % 360.0
            sweep = max(36.0, min(220.0, abs(delta) + 24.0))
            samples.append(BearingSample(bearing_deg=center, sweep_deg=sweep, source="caption"))
            used_spans.append(match.span())

    def _overlaps(span: tuple[int, int]) -> bool:
        """Return ``True`` if ``span`` overlaps any already-matched sweep token."""
        return any(not (span[1] <= s0 or span[0] >= s1) for s0, s1 in used_spans)

    for pattern in (CAPTION_SINGLE_DIR_RE, CAPTION_ADJECTIVE_VIEW_RE):
        for match in pattern.finditer(caption):
            if _overlaps(match.span()):
                continue
            deg = _token_to_degrees(match.group("dir"))
            if deg is not None:
                samples.append(BearingSample(bearing_deg=deg, sweep_deg=36.0, source="caption"))
                used_spans.append(match.span())

    return samples


def resolve_item_bearings(
    item: dict[str, Any],
    caption: str | None,
    *,
    parse_captions: bool = True,
) -> list[BearingSample]:
    """Resolve 3-tier camera viewing bearings for a media item dictionary."""
    if item.get("kind") == "photo":
        if "exif_bearing_deg" in item:
            cached_deg = item.get("exif_bearing_deg")
            if cached_deg is not None:
                return [BearingSample(bearing_deg=float(cached_deg) % 360.0, sweep_deg=36.0, source="exif")]
        elif "path" in item:
            exif_b = extract_exif_bearing(item["path"])
            if exif_b is not None:
                return [exif_b]
    if parse_captions and caption:
        cap_b = parse_caption_bearings(caption)
        if cap_b:
            return cap_b
    return []


def extract_camera_bearing_deg(
    media_path: Path,
    caption: str | None = None,
    kind: str = "photo",
    *,
    parse_captions: bool = True,
) -> tuple[float | None, str | None]:
    """Return ``(bearing_deg, 'exif' | 'caption')`` or ``(None, None)`` for journal media items."""
    if kind == "photo":
        exif_b = extract_exif_bearing(media_path)
        if exif_b is not None:
            return exif_b.bearing_deg, "exif"
    if parse_captions and caption:
        cap_b = parse_caption_bearings(caption)
        if cap_b:
            return cap_b[0].bearing_deg, "caption"
    return None, None
