"""
cairn-log :: Shared Test Suite Fixtures & Helpers (`tests/helpers.py`)
======================================================================

Provides public test helpers for repository path resolution, stdlib GPX 1.1
fallback registration when ``gpxpy`` is absent, synthetic EXIF-geotagged JPEG
creation, synthetic GPX track generation, and quiet CLI execution.
"""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import io
from pathlib import Path
import sys
import types
from typing import Sequence
import xml.etree.ElementTree as ET

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


def ensure_gpxpy_available() -> None:
    """Install a lightweight stdlib XML GPX 1.1 shim only when ``gpxpy`` is not installed."""
    try:
        import gpxpy  # noqa: F401
        import gpxpy.gpx  # noqa: F401
        return
    except ImportError:
        pass

    fake_gpxpy = types.ModuleType("gpxpy")
    fake_gpx_sub = types.ModuleType("gpxpy.gpx")

    class GPXTrackPoint:
        """Minimal GPX 1.1 trackpoint object."""

        def __init__(
            self,
            latitude: float,
            longitude: float,
            elevation: float | None = None,
            time: datetime | None = None,
        ) -> None:
            self.latitude = latitude
            self.longitude = longitude
            self.elevation = elevation
            self.time = time

    class GPXTrackSegment:
        """Minimal GPX 1.1 track segment container."""

        def __init__(self, points: list[GPXTrackPoint] | None = None) -> None:
            self.points: list[GPXTrackPoint] = list(points or [])

    class GPXTrack:
        """Minimal GPX 1.1 track with XML extension list support."""

        def __init__(self, name: str | None = None, description: str | None = None) -> None:
            self.name = name
            self.description = description
            self.segments: list[GPXTrackSegment] = []
            self.extensions: list[ET.Element] = []

    class GPXWaypoint:
        """Minimal GPX 1.1 waypoint with XML extension list support."""

        def __init__(
            self,
            latitude: float,
            longitude: float,
            elevation: float | None = None,
            name: str | None = None,
            description: str | None = None,
            comment: str | None = None,
        ) -> None:
            self.latitude = latitude
            self.longitude = longitude
            self.elevation = elevation
            self.name = name
            self.description = description
            self.comment = comment or ""
            self.extensions: list[ET.Element] = []

    class GPX:
        """Minimal GPX 1.1 root document supporting ``to_xml()`` serialization."""

        def __init__(self) -> None:
            self.creator = ""
            self.name = ""
            self.description = ""
            self.keywords = ""
            self.nsmap: dict[str, str] = {}
            self.tracks: list[GPXTrack] = []
            self.waypoints: list[GPXWaypoint] = []

        def to_xml(self, version: str | None = None) -> str:
            """Serialize tracks, waypoints, and XML extensions to GPX XML text (defaulting to 1.0 like gpxpy)."""
            eff_ver = version if version is not None else "1.0"
            root = ET.Element("gpx", {"version": eff_ver, "creator": self.creator or "cairn-log"})
            meta = ET.SubElement(root, "metadata")
            if self.name:
                ET.SubElement(meta, "name").text = self.name
            if self.description:
                ET.SubElement(meta, "desc").text = self.description
            if self.keywords:
                ET.SubElement(meta, "keywords").text = self.keywords

            for wpt in self.waypoints:
                we = ET.SubElement(root, "wpt", {"lat": f"{wpt.latitude:.7f}", "lon": f"{wpt.longitude:.7f}"})
                if wpt.elevation is not None:
                    ET.SubElement(we, "ele").text = f"{wpt.elevation:.2f}"
                if wpt.name:
                    ET.SubElement(we, "name").text = wpt.name
                if wpt.description:
                    ET.SubElement(we, "desc").text = wpt.description
                if wpt.extensions:
                    ext_el = ET.SubElement(we, "extensions")
                    for child in wpt.extensions:
                        ext_el.append(child)

            for trk in self.tracks:
                te = ET.SubElement(root, "trk")
                if trk.name:
                    ET.SubElement(te, "name").text = trk.name
                if trk.description:
                    ET.SubElement(te, "desc").text = trk.description
                if trk.extensions:
                    ext_el = ET.SubElement(te, "extensions")
                    for child in trk.extensions:
                        ext_el.append(child)
                for seg in trk.segments:
                    se = ET.SubElement(te, "trkseg")
                    for pt in seg.points:
                        pe = ET.SubElement(se, "trkpt", {"lat": f"{pt.latitude:.7f}", "lon": f"{pt.longitude:.7f}"})
                        if pt.elevation is not None:
                            ET.SubElement(pe, "ele").text = f"{pt.elevation:.2f}"
                        if pt.time is not None:
                            ET.SubElement(pe, "time").text = pt.time.astimezone(timezone.utc).strftime(
                                "%Y-%m-%dT%H:%M:%S.%fZ"
                            )
            return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode")

    def parse_gpx_stream(handle: io.TextIOBase | str) -> GPX:
        """Parse GPX 1.1 XML from a text file handle or XML string."""
        xml_text = handle if isinstance(handle, str) else handle.read()
        root = ET.fromstring(xml_text)
        for elem in root.iter():
            if "}" in elem.tag:
                elem.tag = elem.tag.split("}", 1)[1]
        doc = GPX()
        doc.creator = root.attrib.get("creator", "")
        meta = root.find("metadata")
        if meta is not None:
            doc.name = meta.findtext("name") or ""
            doc.description = meta.findtext("desc") or ""
            doc.keywords = meta.findtext("keywords") or ""
        for we in root.findall("wpt"):
            ele_w = we.findtext("ele")
            doc.waypoints.append(
                GPXWaypoint(
                    float(we.attrib["lat"]),
                    float(we.attrib["lon"]),
                    elevation=float(ele_w) if ele_w is not None else None,
                    name=we.findtext("name") or "",
                    description=we.findtext("desc") or "",
                )
            )
        for te in root.findall("trk"):
            trk = GPXTrack(te.findtext("name") or "", te.findtext("desc") or "")
            for se in te.findall("trkseg"):
                seg = GPXTrackSegment()
                for pe in se.findall("trkpt"):
                    ele_t = pe.findtext("ele")
                    tm_t = pe.findtext("time")
                    dt = datetime.fromisoformat(tm_t.replace("Z", "+00:00")) if tm_t else None
                    seg.points.append(
                        GPXTrackPoint(
                            float(pe.attrib["lat"]),
                            float(pe.attrib["lon"]),
                            float(ele_t) if ele_t is not None else None,
                            dt,
                        )
                    )
                trk.segments.append(seg)
            doc.tracks.append(trk)
        return doc

    fake_gpx_sub.GPX = GPX  # type: ignore[attr-defined]
    fake_gpx_sub.GPXTrack = GPXTrack  # type: ignore[attr-defined]
    fake_gpx_sub.GPXTrackSegment = GPXTrackSegment  # type: ignore[attr-defined]
    fake_gpx_sub.GPXTrackPoint = GPXTrackPoint  # type: ignore[attr-defined]
    fake_gpx_sub.GPXWaypoint = GPXWaypoint  # type: ignore[attr-defined]
    fake_gpxpy.gpx = fake_gpx_sub  # type: ignore[attr-defined]
    fake_gpxpy.parse = parse_gpx_stream  # type: ignore[attr-defined]
    sys.modules["gpxpy"] = fake_gpxpy
    sys.modules["gpxpy.gpx"] = fake_gpx_sub


ensure_gpxpy_available()


def decimal_to_dms(deg_val: float) -> tuple[float, float, float]:
    """Convert decimal degrees into ``(deg, min, sec)`` EXIF rational components."""
    abs_v = abs(deg_val)
    d_int = int(abs_v)
    m_float = (abs_v - d_int) * 60.0
    m_int = int(m_float)
    sec = (m_float - m_int) * 60.0
    return (float(d_int), float(m_int), float(sec))


def make_geotagged_jpg(
    path: Path,
    dt_str: str,
    lat: float,
    lon: float,
    alt_m: float = 1900.0,
    *,
    tz_offset: str = "-07:00",
    bearing_deg: float | None = None,
) -> Path:
    """Create a synthetic EXIF-geotagged JPEG with optional ``GPSImgDirection``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (80, 60), (105, 128, 148))
    exif = Image.Exif()
    exif[271] = "GenericCamera"
    exif[272] = "TrailCam X1"
    exif[306] = dt_str
    exif[0x8769] = {36867: dt_str, 36881: tz_offset}
    gps_ifd: dict[int, object] = {
        1: "N" if lat >= 0 else "S",
        2: decimal_to_dms(lat),
        3: "E" if lon >= 0 else "W",
        4: decimal_to_dms(lon),
        5: 0,
        6: float(alt_m),
    }
    if bearing_deg is not None:
        gps_ifd[16] = "T"
        gps_ifd[17] = float(bearing_deg)
    exif[0x8825] = gps_ifd
    img.save(path, format="JPEG", exif=exif)
    return path


def write_synthetic_gpx(
    path: Path,
    start_utc: datetime,
    coords: Sequence[tuple[float, float, float]],
    *,
    creator: str = "onX Backcountry",
    step_minutes: float = 15.0,
) -> Path:
    """Write a synthetic GPX 1.1 track from ``(lat, lon, ele_m)`` tuples spaced by ``step_minutes``."""
    import gpxpy.gpx

    path.parent.mkdir(parents=True, exist_ok=True)
    doc = gpxpy.gpx.GPX()
    doc.creator = creator
    trk = gpxpy.gpx.GPXTrack(name=path.stem)
    seg = gpxpy.gpx.GPXTrackSegment()
    for idx, (lat, lon, ele_m) in enumerate(coords):
        seg.points.append(
            gpxpy.gpx.GPXTrackPoint(
                latitude=lat,
                longitude=lon,
                elevation=ele_m,
                time=start_utc + timedelta(minutes=step_minutes * idx),
            )
        )
    trk.segments.append(seg)
    doc.tracks.append(trk)
    path.write_text(doc.to_xml(version="1.1"), encoding="utf-8")
    return path


def run_cli_quiet(argv: Sequence[str]) -> tuple[int, str, str]:
    """Execute ``cairn_log.cli.main(argv)`` capturing stdout and stderr cleanly."""
    from cairn_log.cli import main as cli_main

    out_buf = io.StringIO()
    err_buf = io.StringIO()
    with redirect_stdout(out_buf), redirect_stderr(err_buf):
        code = cli_main(list(argv))
    return code, out_buf.getvalue(), err_buf.getvalue()
