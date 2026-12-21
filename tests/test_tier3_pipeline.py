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
            if "/core/" in rel or "/terrain/" in rel:
                for node in ast.walk(tree):
                    if isinstance(node, ast.ImportFrom) and node.module:
                        self.assertFalse(
                            "cairn_log.pipeline" in node.module,
                            f"Layer violation: {rel} imports {node.module}",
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
            mock_exif.chmod(0o755)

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
                    cli_main(["tag", "--overview-maps-only", "--verify", "--exiftool", str(mock_exif)]),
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
