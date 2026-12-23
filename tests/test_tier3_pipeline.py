"""
cairn-log :: Tier 3 End-to-End Pipeline & Architecture Verification Suite
=========================================================================

Run via::

    python -m unittest tests/test_tier3_pipeline.py -v
"""

from __future__ import annotations

import ast
import json
import os
import shutil
import sys
import tempfile
import types
import unittest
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
        def __init__(self, latitude, longitude, elevation=None, time=None):
            self.latitude, self.longitude, self.elevation, self.time = latitude, longitude, elevation, time

    class _GPXTrackSegment:
        def __init__(self, points=None):
            self.points = list(points or [])

    class _GPXTrack:
        def __init__(self, name=None, description=None):
            self.name, self.description = name, description
            self.segments = []

    class _GPXWaypoint:
        def __init__(self, latitude, longitude, elevation=None, name=None, description=None):
            self.latitude, self.longitude, self.elevation = latitude, longitude, elevation
            self.name, self.description, self.comment = name, description, ""

    class _GPX:
        def __init__(self):
            self.creator = self.name = self.description = self.keywords = ""
            self.tracks, self.waypoints = [], []

        def to_xml(self, version="1.1"):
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


class TestTier3Architecture(unittest.TestCase):
    """Verify AST validity, docstrings, zero sideways imports, and bug fixes."""

    def test_ast_docstrings_and_layer_discipline(self) -> None:
        """Every Python file parses cleanly, has module/function docstrings, and respects package layers."""
        py_files = [REPO_ROOT / "cairn.py", *sorted((SRC_DIR / "cairn_log").rglob("*.py"))]
        self.assertGreaterEqual(len(py_files), 15)

        for pf in py_files:
            src = pf.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=str(pf))
            self.assertIsNotNone(ast.get_docstring(tree), f"{pf}: missing module docstring")
            undoc = [n.name for n in tree.body if isinstance(n, ast.FunctionDef) and not ast.get_docstring(n)]
            self.assertEqual(undoc, [], f"{pf}: undocumented functions {undoc}")

            rel = pf.relative_to(REPO_ROOT).as_posix()
            if "/core/" in rel or "/terrain/" in rel or "/adapters/" in rel:
                for node in ast.walk(tree):
                    if isinstance(node, ast.ImportFrom) and node.module:
                        self.assertFalse(
                            "cairn_log.pipeline" in node.module,
                            f"Layer violation: {rel} imports {node.module}",
                        )
                    if "/adapters/" in rel:
                        if isinstance(node, ast.Import):
                            for alias in node.names:
                                self.assertNotEqual(
                                    alias.name, "sqlite3", f"Layer violation: adapter {rel} imports sqlite3"
                                )
                        elif isinstance(node, ast.ImportFrom) and node.module:
                            self.assertNotEqual(
                                node.module, "sqlite3", f"Layer violation: adapter {rel} imports sqlite3"
                            )

    def test_pretty_route_title_and_photo_sources_bugfix(self) -> None:
        """Verify unified pretty_route_title strips photo- prefix and photo_sources error message fix."""
        from cairn_log.core.gpx_io import pretty_route_title
        from cairn_log.core.photo_sources import resolve_photo_sources

        self.assertEqual(
            pretty_route_title("photo-20261121-chiricahua-national-monument.gpx"),
            "Chiricahua National Monument",
        )
        self.assertEqual(
            pretty_route_title("onx-20261122-hermit-rest-th-to-santa-maria-spring.gpx"),
            "Hermit Rest TH to Santa Maria Spring",
        )

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            s_yml = t / "sources.yml"
            s_yml.write_text("directories:\n  - /nonexistent/cairn_missing_dir\n", encoding="utf-8")
            with self.assertRaises(FileNotFoundError) as ctx:
                resolve_photo_sources(s_yml)
            msg = str(ctx.exception)
            self.assertIn("Missing or offline directories", msg)
            self.assertNotIn("Paths that are files instead of directories", msg)


class TestTier3EndToEndWorkflow(unittest.TestCase):
    """Run every Tier 3 CLI command end-to-end including NAS archival & _resolved_config.yml."""

    def test_full_multitrip_and_nas_archival_pipeline(self) -> None:
        """Exercise init -> synth -> check -> excel -> units -> sync-splits -> bundle/unbundle -> tag -> maps -> NAS."""
        from cairn_log.cli import main as cli_main
        from cairn_log.core.yaml_io import load_yaml_file

        orig_cwd = Path.cwd()
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            ws = t / "repo_ws"
            ws.mkdir()
            shutil.copy2(REPO_ROOT / "config.yml", ws / "config.yml")

            master_photos = t / "master_photos/2026-11-21"
            coords = [
                ("20261121_100000.jpg", "2026:11:21 10:00:00", 32.0055, -109.3565, 1636.0),
                ("20261121_100500.jpg", "2026:11:21 10:05:00", 32.0062, -109.3555, 1645.0),
                ("20261121_101000.jpg", "2026:11:21 10:10:00", 32.0075, -109.3540, 1665.0),
                ("20261121_101500.jpg", "2026:11:21 10:15:00", 32.0095, -109.3510, 1710.0),
                ("20261121_110000.jpg", "2026:11:21 11:00:00", 32.0130, -109.3350, 1850.0),
                ("20261121_110500.jpg", "2026:11:21 11:05:00", 32.0110, -109.3210, 1980.0),
                ("20261121_111000.jpg", "2026:11:21 11:10:00", 32.0080, -109.3130, 2060.0),
                ("20261121_111500.jpg", "2026:11:21 11:15:00", 32.0072, -109.3120, 2080.0),
            ]
            for fn, dt_s, lat, lon, alt in coords:
                _make_geotagged_jpg(master_photos / fn, dt_s, lat, lon, alt)

            shared_tl = ws / "shared/Timeline.json"
            shared_tl.parent.mkdir(parents=True)
            shared_tl.write_text(
                json.dumps(
                    {
                        "semanticSegments": [
                            {
                                "startTime": "2026-11-21T06:00:00.000-07:00",
                                "endTime": "2026-11-21T09:00:00.000-07:00",
                                "timelinePath": [
                                    {"point": "31.7619°, -106.4850°", "time": "2026-11-21T07:00:00.000-07:00"}
                                ],
                            },
                            {
                                "startTime": "2026-11-21T10:00:00.000-07:00",
                                "endTime": "2026-11-21T11:20:00.000-07:00",
                                "timelinePath": [
                                    {"point": "32.0115°, -109.3420°", "time": "2026-11-21T10:35:00.000-07:00"}
                                ],
                            },
                        ],
                        "rawSignals": [],
                    }
                ),
                encoding="utf-8",
            )

            try:
                os.chdir(ws)

                # 1. `init`
                self.assertEqual(
                    cli_main([
                        "init", "2026-11-21_chiricahua",
                        "--tz", "America/Phoenix",
                        "--tz-label", "MST",
                        "--photos", str(master_photos),
                        "--clip-to-photos", "15",
                    ]),
                    0,
                )
                trip_dir = ws / "trips/2026-11-21_chiricahua"
                self.assertTrue((trip_dir / "trip.yml").is_file())
                self.assertTrue((trip_dir / "sources.yml").is_file())

                # 2. `synth` (auto-selects sole trip!)
                self.assertEqual(
                    cli_main([
                        "synth", "--all", "--mode", "breadcrumb", "--elevation", "exif",
                        "--title", "chiricahua-national-monument",
                    ]),
                    0,
                )
                gpx_out = trip_dir / "gpx/photo-20261121-chiricahua-national-monument.gpx"
                self.assertTrue(gpx_out.is_file())
                self.assertTrue((trip_dir / "output/_resolved_config.yml").is_file())

                # 3. `check`
                self.assertEqual(cli_main(["check"]), 0)

                # 4. `excel --local-only`
                self.assertEqual(cli_main(["excel", "--local-only"]), 0)
                self.assertTrue((trip_dir / "output/gpx_tracks.xlsx").is_file())

                # 5. `units --all --sheets`
                self.assertEqual(cli_main(["units", "--all", "--sheets"]), 0)
                day_out = trip_dir / "output/2026-11-21"
                self.assertTrue((day_out / "_review/manifest.md").is_file())

                # Simulate manual folder split (move last 4 photos into Day01_02) and run `sync-splits`!
                u1_dir = day_out / "Day01_01"
                u2_dir = day_out / "Day01_02"
                u2_dir.mkdir(exist_ok=True)
                for fn in ("20261121_110000.jpg", "20261121_110500.jpg", "20261121_111000.jpg", "20261121_111500.jpg"):
                    shutil.move(str(u1_dir / fn), str(u2_dir / fn))

                self.assertEqual(cli_main(["sync-splits"]), 0)
                updated_trip_yml = load_yaml_file(trip_dir / "trip.yml")
                self.assertEqual(
                    updated_trip_yml["story_units"]["manual_splits"]["2026-11-21"],
                    ["20261121_110000.jpg"],
                )

                # Re-running `units --all` reproduces the exact 2 manual units deterministically!
                self.assertEqual(cli_main(["units", "--all"]), 0)
                self.assertTrue((day_out / "Day01_01").is_dir())
                self.assertTrue((day_out / "Day01_02").is_dir())
                self.assertEqual(len(list((day_out / "Day01_01").glob("*.jpg"))), 4)
                self.assertEqual(len(list((day_out / "Day01_02").glob("*.jpg"))), 4)

                # 6. Descriptions, `bundle`, `unbundle`, and `tag --dry-run`
                desc_day = trip_dir / "descriptions/2026-11-21"
                desc_day.mkdir(parents=True, exist_ok=True)
                (desc_day / "Day01_01_descriptions.md").write_text(
                    '---\nunit: Day01_01\ndate: 2026-11-21\ntitle: "Bonita Canyon Entrance"\n'
                    'expected_count: 4\ntags:\n  - Chiricahua\n  - Day01_01\n---\n\n'
                    '## Story\n\nEntered Bonita Canyon.\n\n## Media\n\n'
                    '- **#01** (`20261121_100000.jpg`): Visitor center looking ENE.\n'
                    '- **#02** (`20261121_100500.jpg`): Canyon walls facing north.\n'
                    '- **#03** (`20261121_101000.jpg`): Rhyolite spires.\n'
                    '- **#04** (`20261121_101500.jpg`): Winding drive up the canyon.\n',
                    encoding="utf-8",
                )
                (desc_day / "Day01_02_descriptions.md").write_text(
                    '---\nunit: Day01_02\ndate: 2026-11-21\ntitle: "Massai Point Overlook"\n'
                    'expected_count: 4\ntags:\n  - Chiricahua\n  - Day01_02\n---\n\n'
                    '## Story\n\nReached Massai Point.\n\n## Media\n\n'
                    '- **#01** (`20261121_110000.jpg`): Upper canyon switchbacks looking SW.\n'
                    '- **#02** (`20261121_110500.jpg`): Balanced rocks along the ridge.\n'
                    '- **#03** (`20261121_111000.jpg`): Massai Point approach.\n'
                    '- **#04** (`20261121_111500.jpg`): Panoramic view looking NNW from Massai Point.\n',
                    encoding="utf-8",
                )

                self.assertEqual(cli_main(["bundle"]), 0)
                bundle_file = trip_dir / "output/_bundles/Day01_all.md"
                self.assertTrue(bundle_file.is_file())
                self.assertFalse((ws / "review_bundles").exists())
                self.assertEqual(cli_main(["unbundle", "--dry-run"]), 0)
                self.assertEqual(cli_main(["tag", "--all", "--dry-run"]), 0)

                # 7. `maps --all --gpx --combine-gpx --offline`
                self.assertEqual(cli_main(["maps", "--all", "--gpx", "--combine-gpx", "--offline"]), 0)
                maps_dir = day_out / "_maps"
                self.assertTrue((maps_dir / "Day01_overview_map.jpg").is_file())
                self.assertTrue((maps_dir / "Day01_01_map.jpg").is_file())
                self.assertTrue((maps_dir / "Day01_02_map.jpg").is_file())
                self.assertTrue((maps_dir / "Day01_2026-11-21_annotated.gpx").is_file())
                # No needless duplication into _maps/ or _review/ by default
                self.assertFalse((maps_dir / gpx_out.name).exists())
                self.assertEqual(list((day_out / "_review").glob("*_descriptions.md")), [])
                self.assertTrue((trip_dir / "output/trip_annotated.gpx").is_file())

                snap_data = load_yaml_file(trip_dir / "output/_resolved_config.yml")
                self.assertEqual(snap_data["trip"]["timezone"], "America/Phoenix")
                self.assertEqual(
                    snap_data["story_units"]["manual_splits"]["2026-11-21"],
                    ["20261121_110000.jpg"],
                )

                # 8. `status` & `clean-cache`
                self.assertEqual(cli_main(["status"]), 0)
                self.assertEqual(cli_main(["clean-cache", "--dry-run"]), 0)

                # 9. Move entire trip directory out to a simulated NAS path & run `--trip <NAS path>`!
                nas_archive = t / "nas_drive/Archives/2026-11-21_chiricahua"
                nas_archive.parent.mkdir(parents=True)
                shutil.move(str(trip_dir), str(nas_archive))

                self.assertEqual(list((ws / "trips").iterdir()), [])
                self.assertFalse((ws / "output").exists())

                self.assertEqual(cli_main(["--trip", str(nas_archive), "status"]), 0)
                self.assertEqual(cli_main(["check", "--trip", str(nas_archive)]), 0)
                self.assertEqual(cli_main(["maps", "--all", "--gpx-only", "--trip", str(nas_archive)]), 0)
                # Opt-in --archive-gpx still works if explicitly requested
                self.assertEqual(cli_main(["maps", "--all", "--gpx-only", "--archive-gpx", "--trip", str(nas_archive)]), 0)
                self.assertTrue((nas_archive / "output/2026-11-21/_maps" / gpx_out.name).is_file())
            finally:
                os.chdir(orig_cwd)


    def test_media_exclude_files_and_capture_culled(self) -> None:
        """Verify media.exclude_files (exact, glob, date-grouped), typo warnings, stale-file guard, and sync-splits --excludes-only."""
        from cairn_log.cli import main as cli_main
        from cairn_log.config import load_config
        from cairn_log.core.gpx_io import pretty_route_title
        from cairn_log.core.photo_sources import scan_media_files
        from cairn_log.core.yaml_io import dump_yaml_text, load_yaml_file

        self.assertEqual(pretty_route_title("photo-20261121-chiricahua-np.gpx"), "Chiricahua NP")
        self.assertEqual(pretty_route_title("photo-20261121-chiricahua-nm.gpx"), "Chiricahua NM")

        orig_cwd = Path.cwd()
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            ws = t / "repo_ws"
            ws.mkdir()
            shutil.copy2(REPO_ROOT / "config.yml", ws / "config.yml")

            raw_dir = t / "raw_photos/2026-11-22"
            shots = [
                ("20261122_140000.jpg", "2026:11:22 14:00:00", 36.0607, -112.2121),
                ("20261122_140500.jpg", "2026:11:22 14:05:00", 36.0604, -112.2140),
                ("20261122_140600.jpg", "2026:11:22 14:06:00", 36.0603, -112.2145),
                ("20261122_141000.jpg", "2026:11:22 14:10:00", 36.0602, -112.2160),
                ("20261122_141000(0).jpg", "2026:11:22 14:10:01", 36.0602, -112.2160),
                ("20261122_141000(1).jpg", "2026:11:22 14:10:02", 36.0602, -112.2160),
                ("20261122_141500.jpg", "2026:11:22 14:15:00", 36.0600, -112.2190),
                ("20261122_142000.jpg", "2026:11:22 14:20:00", 36.0599, -112.2220),
            ]
            for fn, dt_s, lat, lon in shots:
                _make_geotagged_jpg(raw_dir / fn, dt_s, lat, lon, 1800.0)

            try:
                os.chdir(ws)
                self.assertEqual(
                    cli_main(["init", "2026-11-22-gc-test", "--tz", "America/Phoenix", "--tz-label", "MST", "--photos", str(raw_dir)]),
                    0,
                )
                trip_dir = ws / "trips/2026-11-22-gc-test"

                self.assertEqual(cli_main(["synth", "--all", "--mode", "breadcrumb", "--elevation", "exif", "--title", "hermit-trail"]), 0)
                self.assertEqual(cli_main(["units", "--all"]), 0)
                u1 = trip_dir / "output/2026-11-22/Day01_01"
                self.assertEqual(len(list(u1.glob("*.jpg"))), 8)

                # Delete 1 culled shot in output/ and capture it via `sync-splits --excludes-only`
                (u1 / "20261122_140600.jpg").unlink()
                self.assertEqual(cli_main(["sync-splits", "--excludes-only"]), 0)

                trip_data = load_yaml_file(trip_dir / "trip.yml")
                self.assertEqual(trip_data["media"]["exclude_files"]["2026-11-22"], ["20261122_140600.jpg"])

                # Add a burst glob + typo pattern to verify glob matching & unmatched warning
                trip_data["media"]["exclude_files"]["2026-11-22"].extend([
                    "20261122_141000(*).jpg",
                    "20261122_typo_missing.jpg",
                ])
                (trip_dir / "trip.yml").write_text(dump_yaml_text(trip_data), encoding="utf-8")

                cfg = load_config()
                scan = scan_media_files(cfg.paths.photos_dir, cfg)
                kept_names = [f.path.name for f in scan.media_files]
                self.assertEqual(len(kept_names), 5)
                self.assertNotIn("20261122_140600.jpg", kept_names)
                self.assertNotIn("20261122_141000(0).jpg", kept_names)
                self.assertNotIn("20261122_141000(1).jpg", kept_names)
                self.assertIn("20261122_141000.jpg", kept_names)
                self.assertEqual(len(scan.excluded_files), 3)
                self.assertEqual(scan.unmatched_exclude_patterns, ["20261122_typo_missing.jpg"])

                # Verify tagger catches stale excluded files still lingering in output/ BEFORE re-running units
                desc_dir = trip_dir / "descriptions/2026-11-22"
                desc_dir.mkdir(parents=True, exist_ok=True)
                (desc_dir / "Day01_01_descriptions.md").write_text(
                    '---\nunit: Day01_01\ndate: 2026-11-22\ntitle: "Hermit Trail Start"\n'
                    'expected_count: 5\ntags:\n  - Grand Canyon\n---\n\n'
                    '## Story\n\nStepped off the rim.\n\n## Media\n\n'
                    '- **#01** (`20261122_140000.jpg`): Trailhead.\n'
                    '- **#02** (`20261122_140500.jpg`): Upper switchbacks.\n'
                    '- **#03** (`20261122_141000.jpg`): Best pose from burst.\n'
                    '- **#04** (`20261122_141500.jpg`): Coconino bench.\n'
                    '- **#05** (`20261122_142000.jpg`): Santa Maria Spring.\n',
                    encoding="utf-8",
                )
                # Stale burst files still exist in u1 -> tag --dry-run fails!
                self.assertEqual(cli_main(["tag", "--all", "--dry-run"]), 1)

                # Re-running units copies ONLY the 5 non-excluded photos -> tag --dry-run now passes!
                self.assertEqual(cli_main(["units", "--all"]), 0)
                self.assertEqual(len(list(u1.glob("*.jpg"))), 5)
                manifest_txt = (trip_dir / "output/2026-11-22/_review/manifest.md").read_text(encoding="utf-8")
                self.assertNotIn("20261122_140600.jpg", manifest_txt)
                self.assertNotIn("20261122_141000(0).jpg", manifest_txt)
                self.assertEqual(cli_main(["tag", "--all", "--dry-run"]), 0)

                # Check, status, maps, and _resolved_config.yml all honor media.exclude_files
                self.assertEqual(cli_main(["check"]), 0)
                self.assertEqual(cli_main(["status"]), 0)
                self.assertEqual(cli_main(["maps", "--all", "--gpx-only"]), 0)
                snap = load_yaml_file(trip_dir / "output/_resolved_config.yml")
                self.assertIn("20261122_140600.jpg", snap["media"]["exclude_files"])
                self.assertIn("20261122_141000(*).jpg", snap["media"]["exclude_files"])

                # Original raw photos remain completely untouched on disk (all 8 still present!)
                self.assertEqual(len(list(raw_dir.glob("*.jpg"))), 8)
            finally:
                os.chdir(orig_cwd)


    def test_field_notes_ingestion_and_privacy(self) -> None:
        """Verify field_notes.md silent absence, init --with-notes, GPX/frame/unit placement, and [private] filtering."""
        from cairn_log.cli import main as cli_main
        from cairn_log.core.yaml_io import load_yaml_file

        orig_cwd = Path.cwd()
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            ws = t / "repo_ws"
            ws.mkdir()
            shutil.copy2(REPO_ROOT / "config.yml", ws / "config.yml")

            raw_dir = t / "raw_photos/2026-11-22"
            shots = [
                ("20261122_140000.jpg", "2026:11:22 14:00:00", 36.0607, -112.2121),
                ("20261122_140500.jpg", "2026:11:22 14:05:00", 36.0604, -112.2140),
                ("20261122_141000.jpg", "2026:11:22 14:10:00", 36.0602, -112.2160),
                ("20261122_141500.jpg", "2026:11:22 14:15:00", 36.0600, -112.2190),
                ("20261122_160000.jpg", "2026:11:22 16:00:00", 36.0598, -112.2210),
                ("20261122_160500.jpg", "2026:11:22 16:05:00", 36.0597, -112.2218),
                ("20261122_161000.jpg", "2026:11:22 16:10:00", 36.0596, -112.2225),
                ("20261122_161500.jpg", "2026:11:22 16:15:00", 36.0595, -112.2230),
            ]
            for fn, dt_s, lat, lon in shots:
                _make_geotagged_jpg(raw_dir / fn, dt_s, lat, lon, 1800.0)

            try:
                os.chdir(ws)

                # 1. `init` WITHOUT --with-notes does not create field_notes.md; pipeline ignores its absence silently
                self.assertEqual(
                    cli_main(["init", "2026-11-22-fn-test", "--tz", "America/Phoenix", "--tz-label", "MST", "--photos", str(raw_dir)]),
                    0,
                )
                trip_dir = ws / "trips/2026-11-22-fn-test"
                self.assertFalse((trip_dir / "field_notes.md").exists())

                self.assertEqual(cli_main(["synth", "--all", "--mode", "breadcrumb", "--elevation", "exif", "--title", "hermit-trail"]), 0)
                self.assertEqual(cli_main(["units", "--all"]), 0)
                manifest_path = trip_dir / "output/2026-11-22/_review/manifest.md"
                m_no_notes = manifest_path.read_text(encoding="utf-8")
                self.assertNotIn("## Field Notes", m_no_notes)
                self.assertNotIn("### Field Notes", m_no_notes)

                # 2. `init --with-notes --force` creates the starter template cleanly
                self.assertEqual(
                    cli_main(["init", "2026-11-22-fn-test", "--tz", "America/Phoenix", "--tz-label", "MST", "--photos", str(raw_dir), "--with-notes", "--force"]),
                    0,
                )
                self.assertTrue((trip_dir / "field_notes.md").is_file())

                # Set explicit 2-unit manual split (4 items each) so we test in-unit, frame, en-route, and after-unit placement
                trip_yml = trip_dir / "trip.yml"
                trip_yml.write_text(
                    'trip:\n  timezone: "America/Phoenix"\n  timezone_label: "MST"\n  default_days: null\n\n'
                    'story_units:\n  manual_splits:\n    "2026-11-22":\n      - "20261122_160000.jpg"\n',
                    encoding="utf-8",
                )

                # Populate field_notes.md with every supported feature
                (trip_dir / "field_notes.md").write_text(
                    "# Trip Field Notes\n\n"
                    "## Trip\n"
                    "- RecPaks kept our legs noticeably fresher than last year.\n"
                    "- [private] Private trip-level reminder never shown by default.\n\n"
                    "## 2026-11-22\n"
                    "- Cool, crystal-clear morning at Hermit's Rest.\n"
                    "- [14:07] Loose cobbles on the upper switchbacks.\n"
                    "- [15:10 | 36.0599, -112.2200 | audio] Voice memo mid-gap en route down Hermit Gorge.\n"
                    "- [20261122_160500.jpg | retro] Darkened bare dirt patch looked almost cleared for a bivy.\n"
                    "- [16:12 | private] Private remark about another hiker on the bench.\n"
                    "- [20261122_missing.jpg] Typo test falls back cleanly to day notes.\n",
                    encoding="utf-8",
                )

                # 3. Default `units` omits [private] notes, maps visible notes, preserves exact 4+4 item counts
                self.assertEqual(cli_main(["units", "--all"]), 0)
                self.assertEqual(len(list((trip_dir / "output/2026-11-22/Day01_01").glob("*.jpg"))), 4)
                self.assertEqual(len(list((trip_dir / "output/2026-11-22/Day01_02").glob("*.jpg"))), 4)

                m_default = manifest_path.read_text(encoding="utf-8")
                self.assertIn("## Field Notes", m_default)
                self.assertIn("RecPaks kept our legs noticeably fresher", m_default)
                self.assertIn("Cool, crystal-clear morning at Hermit's Rest.", m_default)
                self.assertIn("Loose cobbles on the upper switchbacks.", m_default)
                self.assertIn("Voice memo mid-gap en route down Hermit Gorge.", m_default)
                self.assertIn("audio", m_default)
                self.assertIn("en route", m_default)
                self.assertIn("#02 (`20261122_160500.jpg`)", m_default)
                self.assertIn("Darkened bare dirt patch", m_default)
                self.assertIn("2 `[private]` note(s) omitted", m_default)
                self.assertNotIn("Private trip-level reminder", m_default)
                self.assertNotIn("Private remark about another hiker", m_default)

                # 4. `--include-private-notes` includes private entries explicitly
                self.assertEqual(cli_main(["units", "--all", "--no-copy", "--include-private-notes"]), 0)
                m_priv = manifest_path.read_text(encoding="utf-8")
                self.assertIn("Private trip-level reminder", m_priv)
                self.assertIn("Private remark about another hiker", m_priv)

                # 5. `status` and `_resolved_config.yml` both reflect field_notes.md cleanly
                self.assertEqual(cli_main(["status"]), 0)
                snap = load_yaml_file(trip_dir / "output/_resolved_config.yml")
                self.assertTrue(snap["paths"]["field_notes"].endswith("field_notes.md"))
            finally:
                os.chdir(orig_cwd)


    def test_day_summaries_trip_summary_and_overview_map_tagging(self) -> None:
        """Verify Option A summaries (trip_summary.md + DayXX_summary.md), --for-summary bundle, unbundle, status, and overview-map tagging."""
        from cairn_log.cli import main as cli_main
        from cairn_log.core.descriptions import discover_description_files
        from cairn_log.core.summaries import (
            discover_day_summary_files,
            find_trip_summary_file,
            parse_day_summary_file,
            parse_trip_summary_file,
        )
        from cairn_log.core.yaml_io import load_yaml_file

        orig_cwd = Path.cwd()
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            ws = t / "repo_ws"
            ws.mkdir()
            shutil.copy2(REPO_ROOT / "config.yml", ws / "config.yml")

            raw_dir = t / "raw_photos/2026-11-22"
            shots = [
                ("20261122_140000.jpg", "2026:11:22 14:00:00", 36.0607, -112.2121),
                ("20261122_140500.jpg", "2026:11:22 14:05:00", 36.0604, -112.2140),
                ("20261122_141000.jpg", "2026:11:22 14:10:00", 36.0602, -112.2160),
                ("20261122_141500.jpg", "2026:11:22 14:15:00", 36.0600, -112.2190),
            ]
            for fn, dt_s, lat, lon in shots:
                _make_geotagged_jpg(raw_dir / fn, dt_s, lat, lon, 1800.0)

            # Create a lightweight fake exiftool executable (Python script) to verify exact JSON records written!
            exif_log = t / "exiftool_invocations.json"
            mock_exif = t / "mock_exiftool.py"
            mock_exif.write_text(
                f"#!{sys.executable}\n"
                "import json, sys\n"
                "from pathlib import Path\n"
                f"log_path = Path({str(exif_log)!r})\n"
                "args = sys.argv[1:]\n"
                "json_arg = [a for a in args if a.startswith('-json=')]\n"
                "if json_arg:\n"
                "    rec_path = Path(json_arg[0].split('=', 1)[1])\n"
                "    recs = json.loads(rec_path.read_text(encoding='utf-8'))\n"
                "    prev = json.loads(log_path.read_text(encoding='utf-8')) if log_path.exists() else []\n"
                "    prev.extend(recs)\n"
                "    log_path.write_text(json.dumps(prev, indent=2), encoding='utf-8')\n"
                "    print(f'    {len(recs)} image files updated')\n"
                "elif '-json' in args:\n"
                "    recs = json.loads(log_path.read_text(encoding='utf-8')) if log_path.exists() else []\n"
                "    out = []\n"
                "    for r in recs:\n"
                "        out.append({\n"
                "            'SourceFile': r['SourceFile'],\n"
                "            'Title': r.get('XMP-dc:Title'),\n"
                "            'Description': r.get('XMP-dc:Description'),\n"
                "            'Subject': r.get('XMP-dc:Subject'),\n"
                "        })\n"
                "    print(json.dumps(out))\n",
                encoding="utf-8",
            )
            if os.name == "nt":
                # Windows CreateProcess cannot execute .py shebang scripts directly; wrap in .cmd
                mock_exif_bin = t / "mock_exiftool.cmd"
                mock_exif_bin.write_text(
                    f'@echo off\r\n"{sys.executable}" "{mock_exif}" %*\r\n',
                    encoding="utf-8",
                )
            else:
                mock_exif.chmod(0o755)
                mock_exif_bin = mock_exif

            try:
                os.chdir(ws)
                self.assertEqual(
                    cli_main(["init", "2026-11-22-sum-test", "--tz", "America/Phoenix", "--tz-label", "MST", "--photos", str(raw_dir)]),
                    0,
                )
                trip_dir = ws / "trips/2026-11-22-sum-test"
                self.assertEqual(cli_main(["synth", "--all", "--mode", "breadcrumb", "--elevation", "exif", "--title", "hermit-trail"]), 0)
                self.assertEqual(cli_main(["units", "--all"]), 0)

                # Populate field_notes.md (1 public, 1 private) + 1 unit description
                (trip_dir / "field_notes.md").write_text(
                    "## Trip\n- Public trip reflection.\n- [private] Secret trip note.\n\n"
                    "## 2026-11-22\n- [14:05] Steep switchbacks off the rim.\n",
                    encoding="utf-8",
                )
                desc_day = trip_dir / "descriptions/2026-11-22"
                desc_day.mkdir(parents=True, exist_ok=True)
                (desc_day / "Day01_01_descriptions.md").write_text(
                    '---\nunit: Day01_01\ndate: 2026-11-22\ntitle: "Hermit Trail Rim Descent"\n'
                    'location: "Hermit Trail"\ntrail_mile: "0.00 → 0.45 mi"\n'
                    'elevation_ft: "5,906 → 5,906 ft"\ntime: "2:00 PM – 2:15 PM MST"\n'
                    'expected_count: 4\ntags:\n  - Grand Canyon\n  - Day01_01\n---\n\n'
                    '## Story\n\nStepped off the South Rim onto the Hermit Trail.\n\n'
                    '## Media\n\n'
                    '- **#01** (`20261122_140000.jpg`): MEDIA_ONLY_MARKER_01.\n'
                    '- **#02** (`20261122_140500.jpg`): MEDIA_ONLY_MARKER_02.\n'
                    '- **#03** (`20261122_141000.jpg`): MEDIA_ONLY_MARKER_03.\n'
                    '- **#04** (`20261122_141500.jpg`): MEDIA_ONLY_MARKER_04.\n',
                    encoding="utf-8",
                )

                # 1. `cairn bundle --for-summary` builds compact trip_summary_input.md (strips ## Media & private notes)
                self.assertEqual(cli_main(["bundle", "--for-summary"]), 0)
                sum_in = trip_dir / "output/_bundles/trip_summary_input.md"
                self.assertTrue(sum_in.is_file())
                sum_in_txt = sum_in.read_text(encoding="utf-8")
                self.assertIn("Stepped off the South Rim onto the Hermit Trail.", sum_in_txt)
                self.assertIn("Public trip reflection.", sum_in_txt)
                self.assertIn("Steep switchbacks off the rim.", sum_in_txt)
                self.assertNotIn("MEDIA_ONLY_MARKER_01", sum_in_txt)
                self.assertNotIn("Secret trip note.", sum_in_txt)
                self.assertIn("2026-11-22/Day01_summary.md", sum_in_txt)
                self.assertIn("trip_summary.md", sum_in_txt)

                # 2. Simulate LLM returning `output/_bundles/trip_summaries.md`, then `cairn unbundle --summaries`
                bundles_dir = trip_dir / "output/_bundles"
                (bundles_dir / "trip_summaries.md").write_text(
                    "<!-- BEGIN FILE: trip_summary.md -->\n"
                    "---\n"
                    'trip: "2026-11-22-sum-test"\n'
                    'title: "Grand Canyon Hermit Loop"\n'
                    'dates: "2026-11-22 → 2026-11-22"\n'
                    "days: 1\n"
                    'distance_mi: "0.45 mi"\n'
                    "tags:\n  - Grand Canyon\n"
                    "---\n\n"
                    "## Intro\n\nOpening arc for the canyon test.\n\n"
                    "## Outro\n\nClosing reflection back on the rim.\n"
                    "<!-- END FILE: trip_summary.md -->\n\n"
                    "<!-- BEGIN FILE: 2026-11-22/Day01_summary.md -->\n"
                    "---\n"
                    "day: Day01\n"
                    "date: 2026-11-22\n"
                    'title: "Day 1: South Rim Descent"\n'
                    'route: "Hermit Trail"\n'
                    'distance_mi: "0.45 mi"\n'
                    'elevation_ft: "5,906 → 5,906 ft"\n'
                    "tags:\n  - Grand Canyon\n  - Day01\n"
                    "---\n\n"
                    "## Summary\n\nCool afternoon descent off the South Rim into Hermit Gorge.\n"
                    "<!-- END FILE: 2026-11-22/Day01_summary.md -->\n",
                    encoding="utf-8",
                )

                self.assertEqual(cli_main(["unbundle", "--summaries", "--dry-run"]), 0)
                self.assertFalse((trip_dir / "descriptions/trip_summary.md").exists())

                self.assertEqual(cli_main(["unbundle", "--summaries"]), 0)
                self.assertTrue((trip_dir / "descriptions/trip_summary.md").is_file())
                self.assertTrue((trip_dir / "descriptions/2026-11-22/Day01_summary.md").is_file())

                # 3. Verify unit discovery ignores summaries & parsers read them cleanly
                unit_mds = discover_description_files(trip_dir / "descriptions")
                self.assertEqual([p.name for p in unit_mds], ["Day01_01_descriptions.md"])
                self.assertEqual(len(discover_day_summary_files(trip_dir / "descriptions")), 1)
                ts = parse_trip_summary_file(find_trip_summary_file(trip_dir / "descriptions"))
                self.assertIn("Opening arc", ts.intro)
                self.assertIn("Closing reflection", ts.outro)
                ds = parse_day_summary_file(trip_dir / "descriptions/2026-11-22/Day01_summary.md")
                self.assertEqual(ds.overview_map_filename, "Day01_overview_map.jpg")

                # Re-bundling existing summaries works cleanly
                self.assertEqual(cli_main(["bundle", "--summaries", "--dry-run"]), 0)

                # 4. Before maps exist, `--overview-maps-only --dry-run` gracefully skips unrendered overview map
                self.assertEqual(cli_main(["tag", "--overview-maps-only", "--dry-run"]), 0)
                # Regular unit dry-run ignores summaries by default and passes cleanly
                self.assertEqual(cli_main(["tag", "--all", "--dry-run"]), 0)

                # 5. Render offline map cards (creates Day01_overview_map.jpg) then tag it via mock ExifTool!
                self.assertEqual(cli_main(["maps", "--all", "--offline"]), 0)
                ov_map = trip_dir / "output/2026-11-22/_maps/Day01_overview_map.jpg"
                self.assertTrue(ov_map.is_file())

                self.assertEqual(cli_main(["tag", "--overview-maps-only", "--dry-run", "--strict"]), 0)
                self.assertEqual(
                    cli_main(["tag", "--overview-maps-only", "--verify", "--exiftool", str(mock_exif_bin)]),
                    0,
                )

                # Verify exact ExifTool metadata payload written for Day01_overview_map.jpg
                logged = json.loads(exif_log.read_text(encoding="utf-8"))
                self.assertEqual(len(logged), 1)
                rec = logged[0]
                self.assertTrue(rec["SourceFile"].endswith("Day01_overview_map.jpg"))
                self.assertEqual(rec["XMP-dc:Title"], "Day 1: South Rim Descent")
                self.assertEqual(rec["IPTC:ObjectName"], "Day 1: South Rim Descent")
                self.assertEqual(rec["XMP-dc:Description"], "Cool afternoon descent off the South Rim into Hermit Gorge.")
                self.assertEqual(rec["IPTC:Caption-Abstract"], "Cool afternoon descent off the South Rim into Hermit Gorge.")
                self.assertEqual(rec["XMP-dc:Subject"], ["Grand Canyon", "Day01"])

                # 6. `status` and `_resolved_config.yml` both reflect summaries & tag_overview_maps
                self.assertEqual(cli_main(["status"]), 0)
                snap = load_yaml_file(trip_dir / "output/_resolved_config.yml")
                self.assertIn("tag_overview_maps", snap["tagging"])
            finally:
                os.chdir(orig_cwd)



    def test_weather_ingestion_merge_chart_excel_and_manifest(self) -> None:
        """Verify weather ZIP merge, calibration, tent role-swap detection, chart, Excel tabs, manifest, and single-sensor fallback."""
        import zipfile as zf_mod
        from datetime import timedelta
        from openpyxl import load_workbook
        from cairn_log.cli import main as cli_main
        from cairn_log.config import load_config
        from cairn_log.core.weather import analyze_trip_weather
        from cairn_log.core.yaml_io import load_yaml_file

        orig_cwd = Path.cwd()
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            ws = t / "repo_ws"
            ws.mkdir()
            shutil.copy2(REPO_ROOT / "config.yml", ws / "config.yml")

            # Build 3 days of geotagged photos (Nov 22, 23, 24)
            raw_dir = t / "raw_photos"
            for day_i, d_str in enumerate(("2026-11-22", "2026-11-23", "2026-11-24"), start=1):
                d_compact = d_str.replace("-", "")
                for k, (hhmm, lat, lon, alt) in enumerate([
                    ("10:00:00", 36.060 + day_i * 0.01, -112.210, 1500.0),
                    ("11:00:00", 36.062 + day_i * 0.01, -112.212, 1450.0),
                    ("12:00:00", 36.064 + day_i * 0.01, -112.214, 1400.0),
                    ("13:00:00", 36.066 + day_i * 0.01, -112.216, 1350.0),
                ]):
                    fn = f"{d_compact}_{hhmm.replace(':', '')}.jpg"
                    _make_geotagged_jpg(raw_dir / d_str / fn, f"{d_str.replace('-', ':')} {hhmm}", lat, lon, alt)

            try:
                os.chdir(ws)
                self.assertEqual(
                    cli_main(["init", "2026-11-22-wx-test", "--tz", "America/Phoenix", "--tz-label", "MST", "--photos", str(raw_dir / "2026-11-22"), str(raw_dir / "2026-11-23"), str(raw_dir / "2026-11-24")]),
                    0,
                )
                trip_dir = ws / "trips/2026-11-22-wx-test"
                self.assertEqual(cli_main(["synth", "--all", "--mode", "breadcrumb", "--elevation", "exif"]), 0)

                # 1. Silent absence when no weather CSVs exist
                self.assertEqual(cli_main(["units", "--all"]), 0)
                m1_no_wx = (trip_dir / "output/2026-11-22/_review/manifest.md").read_text(encoding="utf-8")
                self.assertNotIn("## Weather & Microclimate", m1_no_wx)
                self.assertEqual(cli_main(["excel", "--local-only"]), 0)
                wb_no_wx = load_workbook(trip_dir / "output/gpx_tracks.xlsx")
                self.assertNotIn("Weather_Summary", wb_no_wx.sheetnames)
                self.assertEqual(cli_main(["weather"]), 0)

                # 2. Build realistic Govee ZIP archives (CST = MST + 1h, UTF-8 BOM + \xa0 header)
                govee_hdr = "\ufeffTimestamp\xa0for\xa0sample\xa0frequency\xa0every\xa01 min\xa0min,Temperature_Fahrenheit,Relative_Humidity\n"
                rows_a: list[str] = []
                rows_b: list[str] = []

                # Trip window in MST: 2026-11-22 09:00 -> 2026-11-24 14:00 (plus indoor cal Nov 27-29)
                t_cur = datetime(2026, 11, 22, 9, 0, 0)
                t_end = datetime(2026, 11, 24, 15, 0, 0)
                while t_cur <= t_end:
                    # Export timestamp in CST (+1 hour ahead of MST)
                    ts_cst = (t_cur + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
                    ta, rha = 55.0, 45.0
                    tb, rhb = 54.8, 44.2

                    # Night 1 (Nov 22->23): A inside tent (+1.5F, +18% RH), B outside
                    if datetime(2026, 11, 22, 18, 0) <= t_cur <= datetime(2026, 11, 23, 9, 30):
                        tb, rhb = 40.0, 68.0
                        ta, rha = 41.7, 88.0
                        if t_cur == datetime(2026, 11, 23, 5, 0):
                            tb = 38.7
                        # Post-dawn shaded chill at 08:30
                        if datetime(2026, 11, 23, 8, 0) <= t_cur <= datetime(2026, 11, 23, 9, 0):
                            tb, rhb = 38.2, 76.0
                            ta, rha = 39.5, 86.0

                    # Day 2 (Nov 23): Solar pack-lid spike on B at 11:30 MST
                    elif datetime(2026, 11, 23, 11, 15) <= t_cur <= datetime(2026, 11, 23, 11, 45):
                        ta, rha = 82.0, 35.0
                        tb, rhb = 102.5, 22.0

                    # Night 2 (Nov 23->24): ROLE SWAP! B inside tent, A outside
                    elif datetime(2026, 11, 23, 18, 0) <= t_cur <= datetime(2026, 11, 24, 9, 30):
                        ta, rha = 42.2, 69.0
                        tb, rhb = 43.8, 86.0

                    rows_a.append(f"{ts_cst},{ta:.2f},{rha:.1f}\n")
                    rows_b.append(f"{ts_cst},{tb:.2f},{rhb:.1f}\n")
                    t_cur += timedelta(minutes=1)

                # Multi-day quiet indoor calibration baseline (Nov 27-28 CST): A - B = +0.20F, +0.80% RH
                c_cur = datetime(2026, 11, 27, 0, 0, 0)
                c_end = datetime(2026, 11, 29, 0, 0, 0)
                while c_cur <= c_end:
                    ts_cst = c_cur.strftime("%Y-%m-%d %H:%M:%S")
                    rows_a.append(f"{ts_cst},70.20,58.8\n")
                    rows_b.append(f"{ts_cst},70.00,58.0\n")
                    c_cur += timedelta(minutes=1)

                shared_dir = ws / "shared"
                shared_dir.mkdir(exist_ok=True)
                for zname, all_rows in (("thermo_hygro_a.zip", rows_a), ("thermo_hygro_b.zip", rows_b)):
                    mid = len(all_rows) // 2
                    with zf_mod.ZipFile(shared_dir / zname, "w", compression=zf_mod.ZIP_DEFLATED) as zout:
                        zout.writestr("chunk_01.csv", (govee_hdr + "".join(all_rows[:mid])).encode("utf-8"))
                        zout.writestr("chunk_02.csv", (govee_hdr + "".join(all_rows[mid - 5:])).encode("utf-8"))

                # Verify silent absence did NOT create an empty telemetry.sqlite
                db_path = shared_dir / "telemetry.sqlite"
                self.assertFalse(db_path.exists())

                # 3. `cairn weather --merge-zips` (alias `--ingest`) ingests into shared/telemetry.sqlite idempotently
                self.assertEqual(cli_main(["weather", "--merge-zips", "--dry-run"]), 0)
                self.assertFalse(db_path.exists())  # dry-run never creates DB
                self.assertEqual(cli_main(["weather", "--merge-zips"]), 0)
                self.assertTrue(db_path.is_file())
                from cairn_log.core.telemetry_db import TelemetryDB, read_telemetry_db_stats
                stats_1 = read_telemetry_db_stats(db_path)
                self.assertEqual(stats_1.schema_version, 1)
                self.assertEqual(stats_1.weather_device_count, 2)
                self.assertGreater(stats_1.weather_row_count, 10000)
                self.assertEqual(stats_1.ingest_count, 2)

                # Second merge run skips by SHA-256 hash cleanly and is 100% idempotent
                self.assertEqual(cli_main(["weather", "--ingest"]), 0)
                stats_2 = read_telemetry_db_stats(db_path)
                self.assertEqual(stats_2.weather_row_count, stats_1.weather_row_count)

                # `--force` re-ingests without duplicating rows
                self.assertEqual(cli_main(["weather", "--ingest", "--force"]), 0)
                stats_3 = read_telemetry_db_stats(db_path)
                self.assertEqual(stats_3.weather_row_count, stats_1.weather_row_count)

                # Capture SQLite report before archiving slice for exact parity comparison
                rep_sqlite = analyze_trip_weather(load_config())
                self.assertIsNotNone(rep_sqlite)
                self.assertEqual(rep_sqlite.sources[0].scope, "sqlite")

                # 4. `cairn weather --chart --archive-slice` writes tall UTC CSV slice
                self.assertEqual(cli_main(["weather", "--chart", "--archive-slice"]), 0)
                w_log = trip_dir / "output/weather_log.md"
                w_chart = trip_dir / "output/weather_chart.png"
                tall_slice = trip_dir / "weather/weather_samples.csv"
                self.assertTrue(w_log.is_file())
                self.assertTrue(w_chart.is_file() and w_chart.stat().st_size > 5000)
                self.assertTrue(tall_slice.is_file())
                slice_lines = tall_slice.read_text(encoding="utf-8").splitlines()
                self.assertEqual(slice_lines[0], "Timestamp,Device,Temperature_Fahrenheit,Relative_Humidity")
                self.assertTrue(slice_lines[1].split(",")[0].endswith("Z"))

                # Parity check: trip-local tall CSV slice yields identical calibration & night verdicts as SQLite
                rep_slice = analyze_trip_weather(load_config())
                self.assertIsNotNone(rep_slice)
                self.assertEqual(rep_slice.sources[0].scope, "trip")
                self.assertAlmostEqual(rep_slice.calibration.median_dt_f, rep_sqlite.calibration.median_dt_f, places=4)
                self.assertAlmostEqual(rep_slice.calibration.median_drh_pct, rep_sqlite.calibration.median_drh_pct, places=4)
                self.assertEqual(
                    [n.role_code for n in rep_slice.nights],
                    [n.role_code for n in rep_sqlite.nights],
                )

                log_txt = w_log.read_text(encoding="utf-8")
                self.assertIn("A inside / B outside", log_txt)
                self.assertIn("B inside / A outside (ROLE SWAP)", log_txt)
                self.assertIn("102.5°F", log_txt)
                self.assertIn("+0.20°F", log_txt)

                # 5. `cairn units --all` injects ## Weather & Microclimate + unit Weather Cue
                self.assertEqual(cli_main(["units", "--all"]), 0)
                m2_txt = (trip_dir / "output/2026-11-23/_review/manifest.md").read_text(encoding="utf-8")
                self.assertIn("## Weather & Microclimate", m2_txt)
                self.assertIn("A inside / B outside", m2_txt)
                self.assertIn("B inside / A outside (ROLE SWAP)", m2_txt)
                self.assertIn("102.5°F", m2_txt)
                self.assertIn("- **Weather Cue:**", m2_txt)
                self.assertIn("Post-dawn shaded camp", m2_txt)

                # `--no-weather` skips manifest weather injection cleanly
                self.assertEqual(cli_main(["units", "--day", "2", "--no-copy", "--no-weather"]), 0)
                m2_nowx = (trip_dir / "output/2026-11-23/_review/manifest.md").read_text(encoding="utf-8")
                self.assertNotIn("## Weather & Microclimate", m2_nowx)

                # 6. `cairn excel --local-only --weather-hourly` adds Weather_Summary + Weather_Hourly
                self.assertEqual(cli_main(["excel", "--local-only", "--weather-hourly"]), 0)
                wb_wx = load_workbook(trip_dir / "output/gpx_tracks.xlsx")
                self.assertIn("Weather_Summary", wb_wx.sheetnames)
                self.assertIn("Weather_Hourly", wb_wx.sheetnames)
                ws_sum = wb_wx["Weather_Summary"]
                self.assertEqual(ws_sum.max_row, 4)  # header + 3 days
                self.assertGreater(wb_wx["Weather_Hourly"].max_row, 20)

                # `--no-weather` omits both weather Excel tabs
                self.assertEqual(cli_main(["excel", "--local-only", "--no-weather"]), 0)
                wb_nowx2 = load_workbook(trip_dir / "output/gpx_tracks.xlsx")
                self.assertNotIn("Weather_Summary", wb_nowx2.sheetnames)
                self.assertNotIn("Weather_Hourly", wb_nowx2.sheetnames)

                # 7. `cairn bundle --for-summary` includes Weather & Microclimate Summary table
                self.assertEqual(cli_main(["bundle", "--for-summary"]), 0)
                sum_in = (trip_dir / "output/_bundles/trip_summary_input.md").read_text(encoding="utf-8")
                self.assertIn("## Weather & Microclimate Summary", sum_in)
                self.assertIn("ROLE SWAP", sum_in)

                # 8. `cairn status` & `_resolved_config.yml` reflect weather cleanly
                self.assertEqual(cli_main(["status"]), 0)
                snap = load_yaml_file(trip_dir / "output/_resolved_config.yml")
                self.assertIn("weather", snap)
                self.assertEqual(snap["weather"]["export_timezone"], "America/Chicago")

                # 9. Legacy per-sensor CSV parity (backwards compatibility for archived trips without SQLite)
                tall_slice.unlink()
                (trip_dir / "weather/thermo_hygro_a.csv").write_text(govee_hdr + "".join(rows_a), encoding="utf-8")
                (trip_dir / "weather/thermo_hygro_b.csv").write_text(govee_hdr + "".join(rows_b), encoding="utf-8")
                rep_legacy = analyze_trip_weather(load_config())
                self.assertIsNotNone(rep_legacy)
                self.assertEqual(rep_legacy.sources[0].format, "legacy_csv")
                self.assertAlmostEqual(rep_legacy.calibration.median_dt_f, rep_sqlite.calibration.median_dt_f, places=4)
                self.assertAlmostEqual(rep_legacy.calibration.median_drh_pct, rep_sqlite.calibration.median_drh_pct, places=4)
                self.assertEqual(
                    [n.role_code for n in rep_legacy.nights],
                    [n.role_code for n in rep_sqlite.nights],
                )

                # 10. Single-sensor graceful degradation (both SQLite & trip-local)
                (trip_dir / "weather/thermo_hygro_b.csv").unlink()
                with TelemetryDB(db_path, create=False) as db_edit:
                    with db_edit._require_conn():
                        db_edit._require_conn().execute("DELETE FROM weather_samples WHERE device_id = 'b'")
                cfg_single = load_config()
                rep_single = analyze_trip_weather(cfg_single)
                self.assertIsNotNone(rep_single)
                self.assertFalse(rep_single.is_dual_sensor)
                self.assertEqual(len(rep_single.sources), 1)
                self.assertEqual(rep_single.nights[0].role_code, "single_sensor")
            finally:
                os.chdir(orig_cwd)


    def test_telemetry_db_schema_v1_dst_fold_and_arbitrary_devices(self) -> None:
        """Verify Schema v1 tables/views, 3+ arbitrary Govee devices, --import-csv, and DST fall-back fold."""
        import sqlite3
        import zipfile as zf_mod
        from zoneinfo import ZoneInfo
        from cairn_log.adapters.govee import parse_govee_csv_file
        from cairn_log.cli import main as cli_main
        from cairn_log.core.telemetry_db import TelemetryDB, read_telemetry_db_stats

        orig_cwd = Path.cwd()
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)

            # 1. DST fall-back fold handling in America/Chicago (2026-11-01 01:00-01:59 repeats)
            dst_csv = t / "dst_fallback.csv"
            dst_csv.write_text(
                "Timestamp,Temperature_Fahrenheit,Relative_Humidity\n"
                "2026-11-01 00:59:00,68.0,50.0\n"
                "2026-11-01 01:00:00,68.1,50.0\n"
                "2026-11-01 01:59:00,68.2,50.0\n"
                "2026-11-01 01:00:00,68.3,50.0\n"
                "2026-11-01 01:59:00,68.4,50.0\n"
                "2026-11-01 02:00:00,68.5,50.0\n",
                encoding="utf-8",
            )
            parsed_dst = parse_govee_csv_file(dst_csv, device_id="a", export_tz=ZoneInfo("America/Chicago"))
            # Both 01:00 and both 01:59 must map to DISTINCT UTC timestamps (6 rows total, strictly increasing!)
            self.assertEqual(len(parsed_dst.rows), 6)
            ts_list = [r.ts_ms for r in parsed_dst.rows]
            self.assertEqual(ts_list, sorted(set(ts_list)))
            # Gap between first 01:00 (CDT, UTC-5) and second 01:00 (CST, UTC-6) is exactly 3600s
            self.assertEqual(parsed_dst.rows[3].ts_ms - parsed_dst.rows[1].ts_ms, 3_600_000)

            # 2. Schema v1 verification + arbitrary 3rd sensor + --import-csv migration
            ws = t / "ws_phase1"
            ws.mkdir()
            shutil.copy2(REPO_ROOT / "config.yml", ws / "config.yml")
            shared = ws / "shared"
            shared.mkdir()

            # Drop an unconfigured 3rd Govee archive (thermo_hygro_c.zip) and a legacy CSV (thermo_hygro_d.csv)
            hdr = "Timestamp,Temperature_Fahrenheit,Relative_Humidity\n"
            with zf_mod.ZipFile(shared / "thermo_hygro_c.zip", "w") as zout:
                zout.writestr("c.csv", (hdr + "2026-11-22 10:00:00,52.0,40.0\n2026-11-22 10:01:00,52.5,41.0\n").encode("utf-8"))
            (shared / "thermo_hygro_d.csv").write_text(
                hdr + "2026-11-22 10:00:00,53.0,39.0\n2026-11-22 10:01:00,53.5,39.5\n",
                encoding="utf-8",
            )

            try:
                os.chdir(ws)
                self.assertEqual(cli_main(["weather", "--ingest", "--import-csv"]), 0)
                db_p = shared / "telemetry.sqlite"
                stats = read_telemetry_db_stats(db_p)
                self.assertTrue(stats.exists)
                self.assertEqual(stats.schema_version, 1)
                self.assertEqual(stats.weather_device_count, 2)  # c and d!
                self.assertEqual(stats.weather_row_count, 4)

                # Verify all Fenix-9-shaped tables & inspection views exist in Schema v1
                conn = sqlite3.connect(str(db_p))
                objs = {
                    (row[0], row[1])
                    for row in conn.execute("SELECT type, name FROM sqlite_master WHERE type IN ('table', 'view')")
                }
                for tbl in (
                    "devices",
                    "ingest_log",
                    "weather_samples",
                    "bio_steps",
                    "bio_samples",
                    "bio_sleep",
                    "bio_activities",
                    "bio_activity_records",
                    "bio_daily",
                ):
                    self.assertIn(("table", tbl), objs)
                for vw in ("v_weather_samples", "v_bio_steps", "v_bio_samples", "v_bio_sleep"):
                    self.assertIn(("view", vw), objs)
                v_rows = conn.execute("SELECT ts_utc, device_id, temp_f FROM v_weather_samples ORDER BY ts_ms, device_id").fetchall()
                self.assertEqual(len(v_rows), 4)
                self.assertTrue(v_rows[0][0].endswith("Z"))
                conn.close()
            finally:
                os.chdir(orig_cwd)


    def test_biometrics_google_fit_priority_prorate_excel_and_manifest(self) -> None:
        """Verify Google Fit Takeout ingest, source priority, exact pro-rating, stride/vehicle analytics, chart, Excel & manifest."""
        import csv as csv_mod
        import zipfile as zf_mod
        from datetime import timedelta
        from zoneinfo import ZoneInfo
        from openpyxl import load_workbook
        from cairn_log.cli import main as cli_main
        from cairn_log.config import load_config
        from cairn_log.core.biometrics import (
            analyze_trip_biometrics,
            resample_steps_to_bins,
            resolve_steps_by_priority,
        )
        from cairn_log.core.telemetry_db import BioStepRow, dt_to_utc_ms, read_telemetry_db_stats
        from cairn_log.core.yaml_io import load_yaml_file

        # 1. Pure unit check: source-priority interval resolution + exact pro-rating conservation
        t0 = 1_795_200_000_000
        mixed_steps = [
            BioStepRow(t0, t0 + 60_000, "garmin_fenix9", 100),
            BioStepRow(t0, t0 + 120_000, "samsung_SM-S938U_healthconnect", 180),
        ]
        resolved = resolve_steps_by_priority(mixed_steps, ["garmin_fenix9", "samsung_SM-S938U_healthconnect"])
        self.assertEqual(len(resolved), 2)
        self.assertEqual(resolved[0].source, "garmin_fenix9")
        self.assertEqual(resolved[0].steps, 100)
        self.assertEqual(resolved[1].source, "samsung_SM-S938U_healthconnect")
        self.assertEqual(resolved[1].steps, 90)
        bins_30s = [(t0 + k * 30_000, t0 + (k + 1) * 30_000) for k in range(4)]
        prorated = resample_steps_to_bins(resolved, bins_30s)
        self.assertAlmostEqual(sum(prorated), 190.0, places=6)
        self.assertAlmostEqual(prorated[0], 50.0, places=6)
        self.assertAlmostEqual(prorated[2], 45.0, places=6)

        orig_cwd = Path.cwd()
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            ws = t / "repo_bio"
            ws.mkdir()
            shutil.copy2(REPO_ROOT / "config.yml", ws / "config.yml")

            raw_dir = t / "raw_photos"
            for day_i, d_str in enumerate(("2026-11-22", "2026-11-23"), start=1):
                d_compact = d_str.replace("-", "")
                for k in range(6):
                    hh = 10 + k // 2
                    mm = (k % 2) * 30
                    hhmm = f"{hh:02d}:{mm:02d}:00"
                    lat = 36.060 + day_i * 0.01 + k * 0.004
                    lon = -112.210 - k * 0.002
                    alt = 1600.0 - k * 35.0 if day_i == 1 else 1300.0 + k * 40.0
                    fn = f"{d_compact}_{hhmm.replace(':', '')}.jpg"
                    _make_geotagged_jpg(raw_dir / d_str / fn, f"{d_str.replace('-', ':')} {hhmm}", lat, lon, alt)

            try:
                os.chdir(ws)
                self.assertEqual(
                    cli_main([
                        "init", "2026-11-22-bio-test", "--tz", "America/Phoenix", "--tz-label", "MST",
                        "--photos", str(raw_dir / "2026-11-22"), str(raw_dir / "2026-11-23"),
                    ]),
                    0,
                )
                trip_dir = ws / "trips/2026-11-22-bio-test"
                self.assertEqual(cli_main(["synth", "--all", "--mode", "breadcrumb", "--elevation", "exif"]), 0)

                # 2. Silent absence when no biometrics exist (must NOT create telemetry.sqlite)
                db_p = ws / "shared/telemetry.sqlite"
                self.assertEqual(cli_main(["biometrics"]), 0)
                self.assertFalse(db_p.exists())
                self.assertEqual(cli_main(["units", "--all"]), 0)
                self.assertNotIn("## Biometrics & Movement", (trip_dir / "output/2026-11-22/_review/manifest.md").read_text(encoding="utf-8"))
                self.assertEqual(cli_main(["excel", "--local-only"]), 0)
                self.assertNotIn("Biometrics_Summary", load_workbook(trip_dir / "output/gpx_tracks.xlsx").sheetnames)

                # 3. Synthesize realistic Google Fit Takeout ZIP (steps + historical HR + sleep + zero-step heartbeat)
                step_pts: list[dict] = []
                hr_pts: list[dict] = []
                sleep_pts: list[dict] = []
                mst = ZoneInfo("America/Phoenix")

                for day_d in (22, 23):
                    for m_off in range(10):
                        dt_s = datetime(2026, 11, day_d, 8, m_off, 0, tzinfo=mst)
                        s_ns = dt_to_utc_ms(dt_s) * 1_000_000
                        e_ns = (dt_to_utc_ms(dt_s) + 30_000) * 1_000_000
                        step_pts.append({
                            "startTimeNanos": s_ns,
                            "endTimeNanos": e_ns,
                            "originDataSourceId": "raw:com.google.step_count.delta:com.android.healthconnect.phone.abc:samsung:SM-S938U::health_platform",
                            "fitValue": [{"value": {"intVal": 25}}],
                        })
                    t_cur = datetime(2026, 11, day_d, 10, 0, 0, tzinfo=mst)
                    t_stop = datetime(2026, 11, day_d, 12, 30, 0, tzinfo=mst)
                    while t_cur < t_stop:
                        s_ms = dt_to_utc_ms(t_cur)
                        in_rest = (t_cur.hour == 11 and t_cur.minute < 20)
                        st_cnt = 0 if in_rest else 42
                        step_pts.append({
                            "startTimeNanos": s_ms * 1_000_000,
                            "endTimeNanos": (s_ms + 30_000) * 1_000_000,
                            "originDataSourceId": "raw:com.google.step_count.delta:com.android.healthconnect.phone.abc:samsung:SM-S938U::health_platform",
                            "fitValue": [{"value": {"intVal": st_cnt}}],
                        })
                        hr_pts.append({
                            "startTimeNanos": s_ms * 1_000_000,
                            "endTimeNanos": s_ms * 1_000_000,
                            "originDataSourceId": "raw:com.google.heart_rate.bpm:com.fitbit.FitbitMobile:health_platform",
                            "fitValue": [{"value": {"fpVal": 128.0 if not in_rest else 84.0}}],
                        })
                        t_cur += timedelta(minutes=1)

                    hr_pts.append({
                        "startTimeNanos": dt_to_utc_ms(datetime(2026, 11, day_d, 10, 5, 0, tzinfo=mst)) * 1_000_000,
                        "endTimeNanos": dt_to_utc_ms(datetime(2026, 11, day_d, 10, 5, 0, tzinfo=mst)) * 1_000_000,
                        "originDataSourceId": "raw:com.google.heart_rate.bpm:com.fitbit.FitbitMobile:health_platform",
                        "fitValue": [{"value": {"fpVal": 0.0}}],
                    })

                sl_t0 = dt_to_utc_ms(datetime(2026, 11, 22, 22, 0, 0, tzinfo=mst))
                for code, hrs in [(4, 3), (5, 2), (1, 1), (6, 2)]:
                    sl_e = sl_t0 + hrs * 3_600_000
                    sleep_pts.append({
                        "startTimeNanos": sl_t0 * 1_000_000,
                        "endTimeNanos": sl_e * 1_000_000,
                        "originDataSourceId": "raw:com.google.sleep.segment:com.fitbit.FitbitMobile:health_platform",
                        "fitValue": [{"value": {"intVal": code}}],
                    })
                    sl_t0 = sl_e

                shared_dir = ws / "shared"
                shared_dir.mkdir(exist_ok=True)
                takeout_zip = shared_dir / "takeout-test-fit.zip"
                with zf_mod.ZipFile(takeout_zip, "w", compression=zf_mod.ZIP_DEFLATED) as zout:
                    zout.writestr(
                        "Takeout/Fit/All Data/derived_com.google.step_count.delta_com.google.android.gms_estimated_steps.json",
                        json.dumps({"Data Points": step_pts}).encode("utf-8"),
                    )
                    zout.writestr(
                        "Takeout/Fit/All Data/derived_com.google.heart_rate.bpm_com.google.android.gms_merge_heart_rate_bpm.json",
                        json.dumps({"Data Points": hr_pts}).encode("utf-8"),
                    )
                    zout.writestr(
                        "Takeout/Fit/All Data/derived_com.google.sleep.segment_com.google.android.gms_merged.json",
                        json.dumps({"Data Points": sleep_pts}).encode("utf-8"),
                    )

                # 4. `cairn biometrics --ingest` (dry-run, real ingest, SHA-256 skip)
                self.assertEqual(cli_main(["biometrics", "--ingest", "--dry-run"]), 0)
                self.assertFalse(db_p.exists())
                self.assertEqual(cli_main(["biometrics", "--ingest"]), 0)
                self.assertTrue(db_p.is_file())
                st1 = read_telemetry_db_stats(db_p)
                self.assertEqual(st1.bio_step_rows, 280)
                self.assertEqual(st1.bio_sample_rows, 300)
                self.assertEqual(st1.bio_sleep_rows, 4)

                self.assertEqual(cli_main(["biometrics", "--ingest"]), 0)
                self.assertEqual(read_telemetry_db_stats(db_p).bio_step_rows, 280)

                # 5. `cairn biometrics --chart --archive-slice --export-wide`
                wide_p = trip_dir / "output/wide_bio.csv"
                self.assertEqual(
                    cli_main(["biometrics", "--chart", "--archive-slice", "--export-wide", str(wide_p), "--freq", "5min"]),
                    0,
                )
                bio_log = trip_dir / "output/biometrics_log.md"
                bio_chart = trip_dir / "output/biometrics_chart.png"
                self.assertTrue(bio_log.is_file())
                self.assertTrue(bio_chart.is_file() and bio_chart.stat().st_size > 5000)
                self.assertTrue((trip_dir / "biometrics/biometrics_steps.csv").is_file())
                self.assertTrue((trip_dir / "biometrics/biometrics_samples.csv").is_file())
                self.assertTrue((trip_dir / "biometrics/biometrics_sleep.csv").is_file())
                self.assertTrue(wide_p.is_file())
                with wide_p.open("r", encoding="utf-8") as wf:
                    w_hdr = next(csv_mod.reader(wf))
                self.assertIn("hr_bpm", w_hdr)
                self.assertIn("stress", w_hdr)
                self.assertNotIn("distance_m", w_hdr)

                log_txt = bio_log.read_text(encoding="utf-8")
                self.assertIn("Effective Stride & Cadence by Terrain Grade", log_txt)
                self.assertIn("samsung_SM-S938U_healthconnect", log_txt)

                rep_slice = analyze_trip_biometrics(load_config())
                self.assertIsNotNone(rep_slice)
                self.assertEqual(rep_slice.store.scope, "trip")
                self.assertEqual(rep_slice.total_trip_steps, 11420)
                self.assertEqual(rep_slice.days[1].sleep_total_min, 420.0)

                # 6. `cairn units --all` injects ## Biometrics & Movement + Biometrics Cue
                self.assertEqual(cli_main(["units", "--all"]), 0)
                m1_bio = (trip_dir / "output/2026-11-22/_review/manifest.md").read_text(encoding="utf-8")
                self.assertIn("## Biometrics & Movement", m1_bio)
                self.assertIn("- **Biometrics Cue:**", m1_bio)
                self.assertEqual(cli_main(["units", "--day", "1", "--no-copy", "--no-biometrics"]), 0)
                m1_nobio = (trip_dir / "output/2026-11-22/_review/manifest.md").read_text(encoding="utf-8")
                self.assertNotIn("## Biometrics & Movement", m1_nobio)

                # 7. `cairn excel --local-only --biometrics-hourly` adds Biometrics_Summary + Biometrics_Hourly
                self.assertEqual(cli_main(["excel", "--local-only", "--biometrics-hourly"]), 0)
                wb_bio = load_workbook(trip_dir / "output/gpx_tracks.xlsx")
                self.assertIn("Biometrics_Summary", wb_bio.sheetnames)
                self.assertIn("Biometrics_Hourly", wb_bio.sheetnames)
                self.assertEqual(wb_bio["Biometrics_Summary"].max_row, 3)
                self.assertGreater(wb_bio["Biometrics_Hourly"].max_row, 20)

                self.assertEqual(cli_main(["excel", "--local-only", "--no-biometrics"]), 0)
                wb_nobio = load_workbook(trip_dir / "output/gpx_tracks.xlsx")
                self.assertNotIn("Biometrics_Summary", wb_nobio.sheetnames)
                self.assertNotIn("Biometrics_Hourly", wb_nobio.sheetnames)

                # 8. `cairn bundle --for-summary`, `cairn status`, and `_resolved_config.yml`
                self.assertEqual(cli_main(["bundle", "--for-summary"]), 0)
                sum_in = (trip_dir / "output/_bundles/trip_summary_input.md").read_text(encoding="utf-8")
                self.assertIn("## Biometrics & Movement Summary", sum_in)
                self.assertEqual(cli_main(["status"]), 0)
                snap = load_yaml_file(trip_dir / "output/_resolved_config.yml")
                self.assertIn("biometrics", snap)
                self.assertIn("garmin_fenix9", snap["biometrics"]["source_priority"])
            finally:
                os.chdir(orig_cwd)


    def test_gpx_multi_source_priority_and_gap_splicing(self) -> None:
        """Verify GPX source priority (garmin_fenix > onx > breadcrumb), gap splicing, and provenance across CLI stages."""
        import gpxpy.gpx as mod_gpx
        from datetime import timedelta
        from openpyxl import load_workbook
        from cairn_log.cli import main as cli_main
        from cairn_log.config import load_config
        from cairn_log.core.gpx_io import format_gpx_provenance, load_gpx_dir_resolved

        def _write_gpx(path: Path, creator: str, times_min: list[int], ele_offset_m: float = 0.0) -> None:
            g = mod_gpx.GPX()
            g.creator = creator
            trk = mod_gpx.GPXTrack(name=path.stem)
            seg = mod_gpx.GPXTrackSegment()
            base_utc = datetime(2026, 11, 22, 17, 0, 0, tzinfo=timezone.utc)
            for m in times_min:
                t_dt = base_utc + timedelta(minutes=m)
                seg.points.append(
                    mod_gpx.GPXTrackPoint(
                        36.060 + m * 0.0005,
                        -112.210 - m * 0.0003,
                        elevation=1600.0 + ele_offset_m - m * 2.0,
                        time=t_dt,
                    )
                )
            trk.segments.append(seg)
            g.tracks.append(trk)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(g.to_xml(version="1.1"), encoding="utf-8")

        orig_cwd = Path.cwd()
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            ws = t / "repo_gpx_prio"
            ws.mkdir()
            shutil.copy2(REPO_ROOT / "config.yml", ws / "config.yml")

            raw_dir = t / "raw_photos/2026-11-22"
            for m in (0, 10, 20, 30, 40, 50):
                hh = 10 + m // 60
                mm = m % 60
                _make_geotagged_jpg(
                    raw_dir / f"20261122_{hh:02d}{mm:02d}00.jpg",
                    f"2026:11:22 {hh:02d}:{mm:02d}:00",
                    36.060 + m * 0.0005,
                    -112.210 - m * 0.0003,
                    1600.0 - m * 2.0,
                )

            try:
                os.chdir(ws)
                self.assertEqual(
                    cli_main([
                        "init", "2026-11-22-prio-test", "--tz", "America/Phoenix", "--tz-label", "MST",
                        "--photos", str(raw_dir),
                    ]),
                    0,
                )
                trip_dir = ws / "trips/2026-11-22-prio-test"
                gpx_dir = trip_dir / "gpx"

                fenix_mins = list(range(0, 16)) + list(range(35, 51))
                onx_mins = list(range(0, 51))
                _write_gpx(gpx_dir / "fenix-20261122-hermit-trail.gpx", "Garmin Fenix 9 (cairn-log)", fenix_mins)
                _write_gpx(gpx_dir / "onx-20261122-hermit-trail.gpx", "onX Backcountry", onx_mins, ele_offset_m=5.0)
                _write_gpx(gpx_dir / "photo-20261122-breadcrumb.gpx", "cairn-log", [0, 25, 50])

                cfg = load_config()
                resolved = load_gpx_dir_resolved(gpx_dir, cfg)
                self.assertEqual(len(resolved), 1)
                day_gpx = resolved[0]
                self.assertEqual(day_gpx["gpx_source_tag"], "garmin_fenix")
                self.assertEqual(day_gpx["spliced_sources"], ["onx"])
                self.assertEqual(len(day_gpx["points"]), 51)
                self.assertAlmostEqual(day_gpx["source_provenance"]["garmin_fenix"], 32 / 51, places=3)
                self.assertAlmostEqual(day_gpx["source_provenance"]["onx"], 19 / 51, places=3)
                self.assertLessEqual(day_gpx["max_gap_min"], 1.1)
                prov_str = format_gpx_provenance(day_gpx)
                self.assertIn("garmin_fenix", prov_str)
                self.assertIn("onx", prov_str)

                self.assertEqual(cli_main(["check"]), 0)
                self.assertEqual(cli_main(["excel", "--local-only"]), 0)
                wb = load_workbook(trip_dir / "output/gpx_tracks.xlsx")
                day_sheets = [s for s in wb.sheetnames if s.startswith("D0")]
                self.assertEqual(len(day_sheets), 1)
                self.assertEqual(wb[day_sheets[0]].max_row, 52)

                self.assertEqual(cli_main(["units", "--all"]), 0)
                man = (trip_dir / "output/2026-11-22/_review/manifest.md").read_text(encoding="utf-8")
                self.assertIn("multi-source spliced:", man)
                self.assertIn("garmin_fenix", man)
                self.assertEqual(cli_main(["status"]), 0)

                trip_yml = trip_dir / "trip.yml"
                trip_yml.write_text(
                    trip_yml.read_text(encoding="utf-8")
                    + "\ngpx:\n  source_priority:\n    - onx\n    - garmin_fenix\n",
                    encoding="utf-8",
                )
                resolved_rev = load_gpx_dir_resolved(gpx_dir, load_config())
                self.assertEqual(resolved_rev[0]["gpx_source_tag"], "onx")
                self.assertEqual(resolved_rev[0]["spliced_sources"], [])
            finally:
                os.chdir(orig_cwd)

    def test_garmin_fit_adapter_mapping_sanitization_and_gpx_export(self) -> None:
        """Verify Garmin Fenix 9 FIT message mapping, sentinel sanitization, SQLite persistence, and GPX 1.1 export."""
        from zoneinfo import ZoneInfo
        from cairn_log.adapters.garmin_fit import (
            SEMICIRCLES_TO_DEGREES,
            export_garmin_track_to_gpx,
            is_garmin_fit_file,
            parse_garmin_fit_messages,
        )
        from cairn_log.config import load_config
        from cairn_log.core.gpx_io import load_gpx_file
        from cairn_log.core.telemetry_db import TelemetryDB, read_telemetry_db_stats

        t0 = datetime(2027, 2, 10, 15, 0, 0, tzinfo=timezone.utc)
        t1 = datetime(2027, 2, 10, 15, 0, 1, tzinfo=timezone.utc)
        t2 = datetime(2027, 2, 10, 15, 15, 0, tzinfo=timezone.utc)

        messages = {
            "file_id_mesgs": [{"garmin_product": "fenix9_pro"}],
            "session_mesgs": [
                {
                    "start_time": t0,
                    "timestamp": t2,
                    "total_elapsed_time": 900.0,
                    "sport": "hiking",
                    "sub_sport": "rucking",
                    "pack_weight_kg": 15.5,
                    "total_calories": 210,
                    "avg_heart_rate": 134,
                    "max_heart_rate": 158,
                    "avg_cadence": 55,
                    "total_ascent": 180.0,
                    "total_descent": 25.0,
                }
            ],
            "record_mesgs": [
                {
                    "timestamp": t0,
                    "heart_rate": 130,
                    "cadence": 54,
                    "fractional_cadence": 0.5,
                    "enhanced_altitude": 1450.2,
                    "temperature": 14.0,
                    "stamina": 92,
                    "power": 185,
                    "position_lat": int(round(36.065 / SEMICIRCLES_TO_DEGREES)),
                    "position_long": int(round(-112.215 / SEMICIRCLES_TO_DEGREES)),
                },
                {
                    "timestamp": t1,
                    "heart_rate": 0,
                    "cadence": 255,
                    "enhanced_altitude": 1451.0,
                    "temperature": 127,
                    "stamina": 255,
                    "power": 65535,
                    "position_lat": int(round(36.066 / SEMICIRCLES_TO_DEGREES)),
                    "position_long": int(round(-112.216 / SEMICIRCLES_TO_DEGREES)),
                },
            ],
            "monitoring_mesgs": [
                {"timestamp": t0, "steps": 1000, "stress": -2, "body_battery": 82, "respiration_rate": 15.5, "spo2": 97},
                {"timestamp": t2, "steps": 1420, "stress": 34, "body_battery": 78, "respiration_rate": 16.0, "spo2": 255},
            ],
            "hrv_value_mesgs": [
                {"timestamp": t0, "value": 58.5},
                {"timestamp": t1, "value": 65535},
            ],
            "sleep_level_mesgs": [
                {"timestamp": datetime(2027, 2, 10, 6, 0, 0, tzinfo=timezone.utc), "sleep_level": "light"},
                {"timestamp": datetime(2027, 2, 10, 8, 0, 0, tzinfo=timezone.utc), "sleep_level": "deep"},
                {"timestamp": datetime(2027, 2, 10, 9, 30, 0, tzinfo=timezone.utc), "sleep_level": "rem"},
                {"timestamp": datetime(2027, 2, 10, 11, 0, 0, tzinfo=timezone.utc), "sleep_level": "awake"},
            ],
            "daily_summary_mesgs": [
                {
                    "date_local": "2027-02-10",
                    "resting_heart_rate": 52,
                    "hrv_avg_ms": 61.2,
                    "sleep_score": 84,
                    "bb_min": 28,
                    "bb_max": 91,
                    "training_readiness": 77,
                    "vo2_max": 48.5,
                    "active_kcal": 1150,
                    "bmr_kcal": 1780,
                }
            ],
        }

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            fake_fit = t / "activity.fit"
            fake_fit.write_bytes(b"\x0e\x10\x00\x00\x00\x00\x00\x00.FIT\x00\x00")
            self.assertTrue(is_garmin_fit_file(fake_fit))

            parsed = parse_garmin_fit_messages(messages, source_path=fake_fit, source_id="garmin_fenix9")
            self.assertEqual(len(parsed.activities), 1)
            self.assertEqual(parsed.activities[0].pack_weight_kg, 15.5)
            self.assertEqual(parsed.activities[0].avg_cadence_spm, 110.0)
            self.assertEqual(len(parsed.activity_records), 2)
            self.assertEqual(parsed.activity_records[0].hr_bpm, 130)
            self.assertEqual(parsed.activity_records[0].cadence_spm, 109.0)
            self.assertIsNone(parsed.activity_records[1].hr_bpm)
            self.assertIsNone(parsed.activity_records[1].cadence_spm)
            self.assertIsNone(parsed.activity_records[1].temp_c)
            self.assertIsNone(parsed.activity_records[1].stamina_pct)
            self.assertIsNone(parsed.activity_records[1].power_w)

            self.assertEqual(len(parsed.steps), 1)
            self.assertEqual(parsed.steps[0].steps, 420)
            metrics_seen = {(s.metric, s.value) for s in parsed.samples}
            self.assertIn(("stress", 34.0), metrics_seen)
            self.assertNotIn(("stress", -2.0), metrics_seen)
            self.assertIn(("spo2_pct", 97.0), metrics_seen)
            self.assertIn(("hrv_ms", 58.5), metrics_seen)
            self.assertEqual(len(parsed.sleep), 3)
            self.assertEqual([s.stage for s in parsed.sleep], ["light", "deep", "rem"])
            self.assertEqual(len(parsed.daily), 1)
            self.assertEqual(parsed.daily[0].resting_hr, 52)

            db_p = t / "telemetry.sqlite"
            with TelemetryDB(db_p, create=True) as db:
                for dev in parsed.devices:
                    db.register_device(dev)
                db.upsert_bio_steps(parsed.steps)
                db.upsert_bio_samples(parsed.samples)
                db.upsert_bio_sleep(parsed.sleep)
                db.upsert_bio_activities(parsed.activities)
                db.upsert_bio_activity_records(parsed.activity_records)
                db.upsert_bio_daily(parsed.daily)
            st = read_telemetry_db_stats(db_p)
            self.assertEqual(st.bio_step_rows, 1)
            self.assertEqual(st.bio_sleep_rows, 3)
            self.assertEqual(st.bio_activity_rows, 1)
            self.assertEqual(st.bio_daily_rows, 1)

            gpx_out = export_garmin_track_to_gpx(parsed, t / "gpx", ZoneInfo("America/Phoenix"))
            self.assertIsNotNone(gpx_out)
            self.assertTrue(gpx_out.is_file())
            self.assertEqual(gpx_out.name, "fenix-20270210-hiking.gpx")
            cfg = load_config(REPO_ROOT / "config.yml", trip=None, allow_auto_trip=False)
            loaded = load_gpx_file(gpx_out, cfg)
            self.assertEqual(loaded["gpx_source_tag"], "garmin_fenix")
            self.assertEqual(len(loaded["points"]), 2)
            self.assertAlmostEqual(loaded["points"][0]["lat"], 36.065, places=4)


    def test_libreview_cgm_adapter_deinterleave_tz_windows_and_pipeline(self) -> None:
        """Verify LibreView CGM parsing, 2-track DP de-interleaving, travel TZ windows, mmol/L & full CLI pipeline."""
        import io
        from contextlib import redirect_stdout
        from zoneinfo import ZoneInfo
        from openpyxl import load_workbook
        from cairn_log.adapters.libreview import (
            LibreViewTzWindow,
            is_libreview_glucose_csv,
            parse_libreview_csv,
            parse_libreview_window_bound,
        )
        from cairn_log.cli import main as cli_main
        from cairn_log.config import load_config
        from cairn_log.core.biometrics import analyze_trip_biometrics
        from cairn_log.core.telemetry_db import read_telemetry_db_stats

        orig_cwd = Path.cwd()
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            ws = t / "repo_lr"
            ws.mkdir()
            shutil.copy2(REPO_ROOT / "config.yml", ws / "config.yml")
            shared_dir = ws / "shared"
            shared_dir.mkdir(parents=True)

            other_csv = shared_dir / "random.csv"
            other_csv.write_text("col_a,col_b\n1,2\n", encoding="utf-8")
            self.assertFalse(is_libreview_glucose_csv(other_csv))

            lr_csv = shared_dir / "Hiker_glucose_12-22-2026.csv"
            lr_lines = [
                "Glucose Data,Generated on,12-22-2026 10:37 PM UTC,Generated by,Test Hiker",
                "Device,Serial Number,Device Timestamp,Record Type,Historic Glucose mg/dL,Scan Glucose mg/dL,Notes",
                "Libre app,ser-A,11-01-2026 12:55 AM,0,201,,",
                "Libre app,ser-A,11-01-2026 01:00 AM,0,206,,",
                "Libre app,ser-A,11-01-2026 01:00 AM,0,191,,",
                "Libre app,ser-A,11-01-2026 01:05 AM,0,214,,",
                "Libre app,ser-A,11-01-2026 01:05 AM,0,182,,",
                "Libre app,ser-A,11-01-2026 01:10 AM,0,175,,",
                "Libre app,ser-A,11-01-2026 01:10 AM,0,225,,",
                "Libre app,ser-A,11-01-2026 01:15 AM,0,164,,",
                "Libre app,ser-A,11-01-2026 01:15 AM,0,218,,",
                "Libre app,ser-A,11-01-2026 02:00 AM,0,158,,",
                "Libre app,ser-A,11-21-2026 06:50 AM,0,199,,",
                "Libre app,ser-A,11-21-2026 06:55 AM,0,194,,",
                "Libre app,ser-A,11-21-2026 06:55 AM,0,174,,",
                "Libre app,ser-A,11-21-2026 07:00 AM,0,179,,",
                "Libre app,ser-A,11-21-2026 07:00 AM,0,186,,",
                "Libre app,ser-A,11-21-2026 07:05 AM,0,180,,",
                "Libre app,ser-A,11-21-2026 07:05 AM,0,187,,",
                "Libre app,ser-A,11-21-2026 07:10 AM,0,192,,",
                "Libre app,ser-A,11-22-2026 10:00 AM,0,145,,",
                "Libre app,ser-A,11-22-2026 10:15 AM,0,155,,",
                "Libre app,ser-A,11-22-2026 10:30 AM,0,172,,",
                "Libre app,ser-A,11-22-2026 11:00 AM,0,260,,",
                "Libre app,ser-A,11-22-2026 11:30 AM,0,368,,",
                "Libre app,ser-A,11-22-2026 12:00 PM,0,400,,",
                "Libre app,ser-A,11-22-2026 02:00 PM,0,140,,",
                "Libre app,ser-A,11-22-2026 11:30 AM,1,,370,",
                "Libre app,ser-A,11-22-2026 11:31 AM,6,,,",
                "FreeStyle Libre 3,ser-B,11-22-2026 10:00 AM,0,145,,",
                "Libre app,ser-A,11-30-2026 11:45 AM,0,310,,",
                "Libre app,ser-A,11-30-2026 12:50 PM,0,305,,",
            ]
            lr_csv.write_text("\n".join(lr_lines) + "\n", encoding="utf-8")
            self.assertTrue(is_libreview_glucose_csv(lr_csv))

            parsed = parse_libreview_csv(
                lr_csv,
                home_tz=ZoneInfo("America/Chicago"),
                timezone_windows=[
                    LibreViewTzWindow(
                        start_naive=parse_libreview_window_bound("2026-11-21 06:55", is_end=False),
                        end_naive=parse_libreview_window_bound("2026-11-30 11:45", is_end=True),
                        tz=ZoneInfo("America/Phoenix"),
                        tz_name="America/Phoenix",
                    )
                ],
            )
            self.assertEqual(parsed.skipped_event_rows, 1)
            self.assertEqual(parsed.deinterleaved_hours, 2)
            self.assertEqual(parsed.cross_device_duplicates_collapsed, 1)
            self.assertEqual(parsed.scan_points, 1)
            hist_map = {s.ts_ms: s.value for s in parsed.samples if s.metric == "glucose_mg_dl"}
            scan_map = {s.ts_ms: s.value for s in parsed.samples if s.metric == "glucose_scan_mg_dl"}

            ts_dst_cdt = int(datetime(2026, 11, 1, 6, 10, tzinfo=timezone.utc).timestamp() * 1000)
            ts_dst_cst = int(datetime(2026, 11, 1, 7, 10, tzinfo=timezone.utc).timestamp() * 1000)
            self.assertEqual(hist_map[ts_dst_cdt], 225.0)
            self.assertEqual(hist_map[ts_dst_cst], 175.0)

            ts_west_cst = int(datetime(2026, 11, 21, 13, 0, tzinfo=timezone.utc).timestamp() * 1000)
            ts_west_mst = int(datetime(2026, 11, 21, 14, 0, tzinfo=timezone.utc).timestamp() * 1000)
            self.assertEqual(hist_map[ts_west_cst], 186.0)
            self.assertEqual(hist_map[ts_west_mst], 179.0)

            ts_east_1 = int(datetime(2026, 11, 30, 18, 45, tzinfo=timezone.utc).timestamp() * 1000)
            ts_east_2 = int(datetime(2026, 11, 30, 18, 50, tzinfo=timezone.utc).timestamp() * 1000)
            self.assertEqual(hist_map[ts_east_1], 310.0)
            self.assertEqual(hist_map[ts_east_2], 305.0)

            ts_scan = int(datetime(2026, 11, 22, 18, 30, tzinfo=timezone.utc).timestamp() * 1000)
            self.assertEqual(hist_map[ts_scan], 368.0)
            self.assertEqual(scan_map[ts_scan], 370.0)

            mmol_csv = t / "uk_glucose.csv"
            mmol_csv.write_text(
                "Glucose Data,Generated on,12-22-2026 10:00 AM UTC,Generated by,UK Hiker\n"
                "Device,Serial Number,Device Timestamp,Record Type,Historic Glucose mmol/L,Scan Glucose mmol/L\n"
                "Libre app,ser-uk,22-11-2026 08:00,0,10.0,\n",
                encoding="utf-8",
            )
            self.assertTrue(is_libreview_glucose_csv(mmol_csv))
            mmol_res = parse_libreview_csv(mmol_csv, home_tz=timezone.utc)
            self.assertEqual(mmol_res.unit_detected, "mmol/L")
            self.assertAlmostEqual(mmol_res.samples[0].value, 180.18, places=2)

            raw_dir = t / "raw_photos"
            for k in range(6):
                hh = 10 + k // 2
                mm = (k % 2) * 30
                hhmm = f"{hh:02d}:{mm:02d}:00"
                _make_geotagged_jpg(
                    raw_dir / "2026-11-22" / f"20261122_{hhmm.replace(':', '')}.jpg",
                    f"2026:11:22 {hhmm}",
                    36.060 + k * 0.003,
                    -112.210 - k * 0.002,
                    1600.0 - k * 30.0,
                )

            try:
                os.chdir(ws)
                slug = "2026-11-22-gc-cgm-test"
                self.assertEqual(
                    cli_main([
                        "init", slug, "--tz", "America/Phoenix", "--tz-label", "MST",
                        "--photos", str(raw_dir / "2026-11-22"),
                    ]),
                    0,
                )
                trip_dir = ws / "trips" / slug
                self.assertEqual(
                    cli_main(["synth", "--all", "--mode", "breadcrumb", "--elevation", "exif", "--trip", slug]),
                    0,
                )

                self.assertEqual(
                    cli_main([
                        "biometrics", "--ingest",
                        "--tz-window", "2026-11-21 06:55..2026-11-30 11:45=America/Phoenix",
                    ]),
                    0,
                )
                db_stats = read_telemetry_db_stats(shared_dir / "telemetry.sqlite")
                self.assertGreaterEqual(db_stats.bio_sample_rows, 20)

                buf_dup = io.StringIO()
                with redirect_stdout(buf_dup):
                    self.assertEqual(cli_main(["biometrics", "--ingest"]), 0)
                self.assertIn("[SKIP]", buf_dup.getvalue())

                wide_csv = trip_dir / "output" / "wide_cgm.csv"
                self.assertEqual(
                    cli_main([
                        "biometrics", "--chart", "--archive-slice",
                        "--export-wide", str(wide_csv), "--freq", "30min", "--trip", slug,
                    ]),
                    0,
                )
                log_txt = (trip_dir / "output" / "biometrics_log.md").read_text(encoding="utf-8")
                self.assertIn("Continuous Glucose (CGM) Summary", log_txt)
                self.assertTrue((trip_dir / "output" / "biometrics_chart.png").is_file())
                self.assertTrue((trip_dir / "biometrics" / "biometrics_samples.csv").is_file())
                wide_txt = wide_csv.read_text(encoding="utf-8")
                self.assertIn("glucose_mg_dl", wide_txt.splitlines()[0])
                self.assertIn("368.00", wide_txt)

                self.assertEqual(
                    cli_main(["excel", "--local-only", "--biometrics-hourly", "--trip", slug]),
                    0,
                )
                wb = load_workbook(trip_dir / "output" / "gpx_tracks.xlsx")
                bs_headers = [c.value for c in wb["Biometrics_Summary"][1]]
                bh_headers = [c.value for c in wb["Biometrics_Hourly"][1]]
                self.assertIn("CGM_Avg_mg_dL", bs_headers)
                self.assertIn("CGM_Over_350_pts", bs_headers)
                self.assertIn("CGM_Avg_mg_dL", bh_headers)

                self.assertEqual(cli_main(["units", "--all", "--no-copy", "--trip", slug]), 0)
                manifest_txt = (trip_dir / "output" / "2026-11-22" / "_review" / "manifest.md").read_text(
                    encoding="utf-8"
                )
                self.assertIn("Blood Glucose (CGM):", manifest_txt)

                buf_st = io.StringIO()
                with redirect_stdout(buf_st):
                    self.assertEqual(cli_main(["status", "--trip", slug]), 0)
                st_out = buf_st.getvalue()
                self.assertIn("CGM", st_out)
                self.assertIn("samples", st_out)

                (shared_dir / "telemetry.sqlite").unlink()
                cfg_nas = load_config(ws / "config.yml", trip=slug)
                rep_nas = analyze_trip_biometrics(cfg_nas)
                self.assertIsNotNone(rep_nas)
                assert rep_nas is not None
                self.assertEqual(rep_nas.store.scope, "trip")
                self.assertEqual(rep_nas.days[0].glucose_sample_count, 7)
                self.assertEqual(rep_nas.days[0].glucose_over_350_count, 2)
            finally:
                os.chdir(orig_cwd)


    def test_timeline_json_auto_tz_windows_and_csv_boundary_snapping(self) -> None:
        """Verify Timeline.json auto-infers travel TZ windows (ignoring home DST), snaps to CSV flips, & loads shared YAML."""
        import io
        from contextlib import redirect_stdout
        from zoneinfo import ZoneInfo
        from cairn_log.adapters.libreview import parse_libreview_csv
        from cairn_log.cli import main as cli_main
        from cairn_log.core.telemetry_db import TelemetryDB
        from cairn_log.core.tz_history import extract_timeline_tz_windows, load_shared_timezone_windows

        orig_cwd = Path.cwd()
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            ws = t / "repo_tl_tz"
            ws.mkdir()
            shutil.copy2(REPO_ROOT / "config.yml", ws / "config.yml")
            shared_dir = ws / "shared"
            shared_dir.mkdir(parents=True)

            # Mirror real Android Timeline.json structure:
            # - Home CDT (-300) in Aug, Colorado MDT (-360) in Aug, Home CST (-360) in Nov,
            #   and Grand Canyon MST (-420) starting via transition seg 08:04:47-06:00 -> 09:54:59-06:00 (-360 .. -420)
            tl_data = {
                "semanticSegments": [
                    # Home CDT in August (-300 == America/Chicago CDT) -> must NOT create a travel window
                    {
                        "startTime": "2026-08-10T08:00:00.000-06:00",
                        "endTime": "2026-08-10T18:00:00.000-06:00",
                        "startTimeTimezoneUtcOffsetMinutes": -300,
                        "endTimeTimezoneUtcOffsetMinutes": -300,
                    },
                    # Colorado MDT in August (-360 != -300 CDT) -> MUST create a travel window
                    {
                        "startTime": "2026-08-15T12:00:00.000-06:00",
                        "endTime": "2026-08-21T16:00:00.000-06:00",
                        "startTimeTimezoneUtcOffsetMinutes": -360,
                        "endTimeTimezoneUtcOffsetMinutes": -360,
                    },
                    # Home CST in Nov (-360 == America/Chicago CST) + timelinePath wrapper (None offsets)
                    {
                        "startTime": "2026-11-21T07:00:00.000-06:00",
                        "endTime": "2026-11-21T09:00:00.000-06:00",
                    },
                    {
                        "startTime": "2026-11-21T00:57:29.000-06:00",
                        "endTime": "2026-11-21T08:04:47.000-06:00",
                        "startTimeTimezoneUtcOffsetMinutes": -360,
                        "endTimeTimezoneUtcOffsetMinutes": -360,
                    },
                    # Exact westbound crossing segment (-360 -> -420)
                    {
                        "startTime": "2026-11-21T08:04:47.000-06:00",
                        "endTime": "2026-11-21T09:54:59.000-06:00",
                        "startTimeTimezoneUtcOffsetMinutes": -360,
                        "endTimeTimezoneUtcOffsetMinutes": -420,
                    },
                    {
                        "startTime": "2026-11-21T09:54:59.000-06:00",
                        "endTime": "2026-11-30T11:30:00.000-06:00",
                        "startTimeTimezoneUtcOffsetMinutes": -420,
                        "endTimeTimezoneUtcOffsetMinutes": -420,
                    },
                    # Eastbound crossing segment (-420 -> -360)
                    {
                        "startTime": "2026-11-30T11:30:00.000-06:00",
                        "endTime": "2026-11-30T13:15:00.000-06:00",
                        "startTimeTimezoneUtcOffsetMinutes": -420,
                        "endTimeTimezoneUtcOffsetMinutes": -360,
                    },
                    {
                        "startTime": "2026-11-30T13:15:00.000-06:00",
                        "endTime": "2026-11-30T18:00:00.000-06:00",
                        "startTimeTimezoneUtcOffsetMinutes": -360,
                        "endTimeTimezoneUtcOffsetMinutes": -360,
                    },
                ]
            }
            tl_path = shared_dir / "Timeline.json"
            tl_path.write_text(json.dumps(tl_data), encoding="utf-8")

            inferred = extract_timeline_tz_windows(tl_path, ZoneInfo("America/Chicago"))
            self.assertEqual(len(inferred), 2)
            self.assertEqual(inferred[0].tz_name, "UTC-06:00")
            self.assertEqual(inferred[1].tz_name, "UTC-07:00")
            self.assertTrue(inferred[1].snappable)

            # Optional gitignored shared/timezone_windows.yml for pre-Timeline trip (2024)
            shared_yml = shared_dir / "timezone_windows.yml"
            shared_yml.write_text(
                "timezone_windows:\n"
                "  - start: '2024-07-10 08:00'\n"
                "    end: '2024-07-14 16:00'\n"
                "    timezone: 'America/Denver'\n",
                encoding="utf-8",
            )
            shared_wins = load_shared_timezone_windows(shared_yml)
            self.assertEqual(len(shared_wins), 1)
            self.assertFalse(shared_wins[0].snappable)

            # CSV with Nov 21 duplicate hour at 06:55..07:05 (~2h before Timeline's 08:54:59 MST end of crossing seg)
            # AND Nov 30 forward 65m gap at 11:45 -> 12:50 (~1.25h after Timeline's 10:30 MST start of crossing seg)
            lr_csv = shared_dir / "auto_tz_glucose.csv"
            lr_csv.write_text(
                "\n".join([
                    "Glucose Data,Generated on,12-22-2026 10:37 PM UTC,Generated by,Test Hiker",
                    "Device,Serial Number,Device Timestamp,Record Type,Historic Glucose mg/dL,Scan Glucose mg/dL",
                    # Pre-Timeline 2024 trip covered by shared/timezone_windows.yml (MDT = UTC-6)
                    "FreeStyle Libre 3,ser-old,07-12-2024 10:00 AM,0,130,",
                    # Nov 21 westbound crossing (06:55..07:05 duplicate hour) + 07:55 MST (between flip & Timeline seg end!)
                    "Libre app,ser-A,11-21-2026 06:50 AM,0,199,",
                    "Libre app,ser-A,11-21-2026 06:55 AM,0,194,",
                    "Libre app,ser-A,11-21-2026 06:55 AM,0,174,",
                    "Libre app,ser-A,11-21-2026 07:00 AM,0,179,",
                    "Libre app,ser-A,11-21-2026 07:00 AM,0,186,",
                    "Libre app,ser-A,11-21-2026 07:05 AM,0,180,",
                    "Libre app,ser-A,11-21-2026 07:05 AM,0,187,",
                    "Libre app,ser-A,11-21-2026 07:55 AM,0,232,",
                    # Nov 22 mid-trip MST
                    "Libre app,ser-A,11-22-2026 12:25 PM,0,400,",
                    # Nov 30 eastbound crossing: 11:45 MST (18:45 UTC) -> 12:50 CST (18:50 UTC)
                    "Libre app,ser-A,11-30-2026 11:45 AM,0,390,",
                    "Libre app,ser-A,11-30-2026 12:50 PM,0,385,",
                ]) + "\n",
                encoding="utf-8",
            )

            # Ingest with ZERO --tz-window flags -> Timeline.json + shared/timezone_windows.yml must handle all 3!
            try:
                os.chdir(ws)
                buf = io.StringIO()
                with redirect_stdout(buf):
                    self.assertEqual(cli_main(["biometrics", "--ingest"]), 0)
                out = buf.getvalue()
                self.assertIn("Timeline.json", out)
                self.assertIn("shared_yml", out)

                with TelemetryDB(shared_dir / "telemetry.sqlite", create=False) as db:
                    rows = db.query_bio_samples(metrics=["glucose_mg_dl"])
                by_ts = {r.ts_ms: r.value for r in rows}

                # 2024-07-12 10:00 MDT (-06:00) == 16:00 UTC (via shared/timezone_windows.yml)
                self.assertEqual(by_ts[int(datetime(2024, 7, 12, 16, 0, tzinfo=timezone.utc).timestamp() * 1000)], 130.0)
                # 2026-11-21 07:00 CST (13:00 UTC)=186, 07:00 MST (14:00 UTC)=179, 07:55 MST (14:55 UTC)=232 (snapped!)
                self.assertEqual(by_ts[int(datetime(2026, 11, 21, 13, 0, tzinfo=timezone.utc).timestamp() * 1000)], 186.0)
                self.assertEqual(by_ts[int(datetime(2026, 11, 21, 14, 0, tzinfo=timezone.utc).timestamp() * 1000)], 179.0)
                self.assertEqual(by_ts[int(datetime(2026, 11, 21, 14, 55, tzinfo=timezone.utc).timestamp() * 1000)], 232.0)
                # 2026-11-22 12:25 MST (-07:00) == 19:25 UTC
                self.assertEqual(by_ts[int(datetime(2026, 11, 22, 19, 25, tzinfo=timezone.utc).timestamp() * 1000)], 400.0)
                # 2026-11-30 11:45 MST (18:45 UTC)=390 -> 12:50 CST (18:50 UTC)=385 (snapped 5-min continuity!)
                self.assertEqual(by_ts[int(datetime(2026, 11, 30, 18, 45, tzinfo=timezone.utc).timestamp() * 1000)], 390.0)
                self.assertEqual(by_ts[int(datetime(2026, 11, 30, 18, 50, tzinfo=timezone.utc).timestamp() * 1000)], 385.0)
            finally:
                os.chdir(orig_cwd)


if __name__ == "__main__":
    unittest.main(verbosity=2)
