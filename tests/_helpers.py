"""
cairn-log :: Shared Test Suite Fixtures & Helpers
=================================================

Provides repository path setup, a lightweight stdlib GPX 1.1 fallback mock when
``gpxpy`` is absent, and a synthetic EXIF-geotagged JPEG generator.
"""

from __future__ import annotations

import sys
import types
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


def _ensure_gpxpy_available() -> None:
    """Install a lightweight stdlib XML GPX 1.1 mock only if gpxpy is absent."""
    try:
        import gpxpy  # noqa: F401
        import gpxpy.gpx  # noqa: F401
        return
    except ImportError:
        pass

    fake_gpxpy = types.ModuleType("gpxpy")
    fake_gpx_sub = types.ModuleType("gpxpy.gpx")

    class _GPXTrackPoint:
        """Minimal GPX trackpoint mock."""

        def __init__(self, latitude, longitude, elevation=None, time=None):
            self.latitude, self.longitude, self.elevation, self.time = latitude, longitude, elevation, time

    class _GPXTrackSegment:
        """Minimal GPX track segment mock."""

        def __init__(self, points=None):
            self.points = list(points or [])

    class _GPXTrack:
        """Minimal GPX track mock."""

        def __init__(self, name=None, description=None):
            self.name, self.description = name, description
            self.segments = []

    class _GPXWaypoint:
        """Minimal GPX waypoint mock."""

        def __init__(self, latitude, longitude, elevation=None, name=None, description=None):
            self.latitude, self.longitude, self.elevation = latitude, longitude, elevation
            self.name, self.description, self.comment = name, description, ""

    class _GPX:
        """Minimal GPX document mock."""

        def __init__(self):
            self.creator = self.name = self.description = self.keywords = ""
            self.tracks, self.waypoints = [], []

        def to_xml(self, version="1.1"):
            """Serialize mock GPX tracks and waypoints to GPX 1.1 XML."""
            root = ET.Element("gpx", {"version": version, "creator": self.creator})
            meta = ET.SubElement(root, "metadata")
            if self.name:
                ET.SubElement(meta, "name").text = self.name
            if self.description:
                ET.SubElement(meta, "desc").text = self.description
            if self.keywords:
                ET.SubElement(meta, "keywords").text = self.keywords
            for w in self.waypoints:
                we = ET.SubElement(root, "wpt", {"lat": f"{w.latitude:.7f}", "lon": f"{w.longitude:.7f}"})
                if w.name:
                    ET.SubElement(we, "name").text = w.name
                if w.description:
                    ET.SubElement(we, "desc").text = w.description
            for t in self.tracks:
                te = ET.SubElement(root, "trk")
                if t.name:
                    ET.SubElement(te, "name").text = t.name
                if t.description:
                    ET.SubElement(te, "desc").text = t.description
                for seg in t.segments:
                    se = ET.SubElement(te, "trkseg")
                    for p in seg.points:
                        pe = ET.SubElement(se, "trkpt", {"lat": f"{p.latitude:.7f}", "lon": f"{p.longitude:.7f}"})
                        if p.elevation is not None:
                            ET.SubElement(pe, "ele").text = f"{p.elevation:.2f}"
                        if p.time is not None:
                            ET.SubElement(pe, "time").text = p.time.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode")

    def _fake_parse(f):
        """Parse GPX 1.1 XML into lightweight mock objects."""
        root = ET.fromstring(f.read())
        for elem in root.iter():
            if "}" in elem.tag:
                elem.tag = elem.tag.split("}", 1)[1]
        g = _GPX()
        g.creator = root.attrib.get("creator", "")
        meta = root.find("metadata")
        if meta is not None:
            g.name = meta.findtext("name") or ""
            g.description = meta.findtext("desc") or ""
            g.keywords = meta.findtext("keywords") or ""
        for we in root.findall("wpt"):
            g.waypoints.append(_GPXWaypoint(
                float(we.attrib["lat"]), float(we.attrib["lon"]),
                name=we.findtext("name") or "", description=we.findtext("desc") or "",
            ))
        for te in root.findall("trk"):
            trk = _GPXTrack(te.findtext("name") or "", te.findtext("desc") or "")
            for se in te.findall("trkseg"):
                seg = _GPXTrackSegment()
                for pe in se.findall("trkpt"):
                    ele_t = pe.findtext("ele")
                    tm_t = pe.findtext("time")
                    dt = datetime.fromisoformat(tm_t.replace("Z", "+00:00")) if tm_t else None
                    seg.points.append(_GPXTrackPoint(
                        float(pe.attrib["lat"]), float(pe.attrib["lon"]),
                        float(ele_t) if ele_t is not None else None, dt,
                    ))
                trk.segments.append(seg)
            g.tracks.append(trk)
        return g

    fake_gpx_sub.GPX, fake_gpx_sub.GPXTrack = _GPX, _GPXTrack
    fake_gpx_sub.GPXTrackSegment, fake_gpx_sub.GPXTrackPoint = _GPXTrackSegment, _GPXTrackPoint
    fake_gpx_sub.GPXWaypoint = _GPXWaypoint
    fake_gpxpy.gpx, fake_gpxpy.parse = fake_gpx_sub, _fake_parse
    sys.modules["gpxpy"] = fake_gpxpy
    sys.modules["gpxpy.gpx"] = fake_gpx_sub


_ensure_gpxpy_available()


def _make_geotagged_jpg(path: Path, dt_str: str, lat: float, lon: float, alt_m: float = 1900.0) -> None:
    """Create a tiny valid JPEG with EXIF DateTimeOriginal, OffsetTimeOriginal, and GPS."""
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (64, 48), (110, 130, 145))
    exif = Image.Exif()
    exif[271] = "samsung"
    exif[272] = "Galaxy S25 Ultra"
    exif[306] = dt_str
    exif[0x8769] = {36867: dt_str, 36881: "-07:00"}

    def _dms(v: float) -> tuple[float, float, float]:
        """Convert decimal degrees into ``(deg, min, sec)`` EXIF components."""
        av = abs(v)
        d = int(av)
        mf = (av - d) * 60.0
        m = int(mf)
        s = (mf - m) * 60.0
        return (float(d), float(m), float(s))

    exif[0x8825] = {
        1: "N" if lat >= 0 else "S",
        2: _dms(lat),
        3: "E" if lon >= 0 else "W",
        4: _dms(lon),
        5: 0,
        6: float(alt_m),
    }
    img.save(path, format="JPEG", exif=exif)
