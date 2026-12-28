"""
cairn-log :: Pipeline & Core DRY Consolidation, Isolation & Template Parity Tests
=================================================================================

Verifies:
  1. Zero-Pillow ``pipeline.tagger`` subprocess isolation, ``core.gpx_alignment``
     decomposition (`< 630` LOC on ``core.gpx_io``), and ``OVERVIEW_MAP_RE`` parity
  2. ``cairn init`` starter ``shared/*.yml`` template parity against
     ``examples/*.example.yml``, canonical telemetry slice filename constants,
     and pruned ``core.telemetry_db`` re-exports
  3. Unified ``load_filtered_gpx_tracks`` day/default-days/conflict resolution
     and ``CairnConfig.with_paths`` adoption across pipeline stages
"""

from __future__ import annotations

import ast
from datetime import datetime, timezone
import os
from pathlib import Path
import shutil
import subprocess
import sys
import json
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

from tests.helpers import REPO_ROOT, ensure_gpxpy_available, make_geotagged_jpg, run_cli_quiet, write_synthetic_gpx

from cairn_log.config import load_config
from cairn_log.core.journal_model import compile_journal_trip_data
from cairn_log.core.media_io import rational_to_float
from cairn_log.renderers.excel_workbook import build_trip_excel_workbook
from cairn_log.renderers.journal_bundle import write_journal_bundle
from cairn_log.core import telemetry_db
from cairn_log.core.gpx_alignment import (
    estimate_best_clock_offset_sec,
    evaluate_photo_gpx_alignment,
    load_optional_waypoints,
)
from cairn_log.core.gpx_io import is_annotated_gpx_filename, load_filtered_gpx_tracks
from cairn_log.domain.yaml_io import load_yaml_file, load_yaml_mapping

ensure_gpxpy_available()


class TestPipelineDryAndIsolation(unittest.TestCase):
    """Regression and ratchet tests for pipeline/core DRY consolidation and zero-PIL tagger isolation."""

    def test_zero_pil_tagger_import_and_gpx_alignment_split(self) -> None:
        """Verify pipeline.tagger runs without Pillow and core/gpx_alignment.py split keeps gpx_io compact."""
        gpx_io_loc = len((REPO_ROOT / "src/cairn_log/core/gpx_io.py").read_text(encoding="utf-8").splitlines())
        gpx_al_loc = len((REPO_ROOT / "src/cairn_log/core/gpx_alignment.py").read_text(encoding="utf-8").splitlines())
        self.assertLess(gpx_io_loc, 630)
        self.assertLess(gpx_al_loc, 200)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy2(REPO_ROOT / "config.yml", root / "config.yml")
            tdir = root / "trips" / "2026-08-10_tag"
            unit_dir = tdir / "output" / "2026-08-10" / "Day01_01"
            maps_dir = tdir / "output" / "2026-08-10" / "_maps"
            desc_dir = tdir / "descriptions"
            unit_dir.mkdir(parents=True)
            maps_dir.mkdir(parents=True)
            desc_dir.mkdir(parents=True)

            (tdir / "trip.yml").write_text('trip:\n  timezone: "UTC"\n', encoding="utf-8")
            (unit_dir / "IMG_01.jpg").write_bytes(b"jpeg-stub")
            (maps_dir / "Day01_overview_map.jpg").write_bytes(b"ov-stub")
            (desc_dir / "Day01_01_descriptions.md").write_text(
                "---\nunit: Day01_01\ntitle: Ridge\nexpected_count: 1\n---\n"
                "## Story\nClean granite.\n## Media\n- `IMG_01.jpg`: Summit cairn.\n",
                encoding="utf-8",
            )
            (desc_dir / "Day01_summary.md").write_text(
                "---\nday: Day01\ndate: 2026-08-10\ntitle: Day One\n---\n## Summary\nFull ridge traverse.\n",
                encoding="utf-8",
            )

            # Subprocess with PIL completely masked must import pipeline.tagger and validate 2 targets cleanly
            code = "\n".join([
                "import argparse, sys",
                "sys.modules['PIL'] = None",
                "sys.modules['PIL.Image'] = None",
                "from cairn_log.config import load_config",
                "from cairn_log.pipeline import tagger",
                "p = argparse.ArgumentParser()",
                "tagger.add_cli_arguments(p)",
                f"cfg = load_config({str(root / 'config.yml')!r}, require_trip=True)",
                "rc = tagger.run(p.parse_args(['--validate-only']), cfg)",
                "print('RC=' + str(rc))",
            ])
            env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(REPO_ROOT / "src"))
            proc = subprocess.run(
                [sys.executable, "-B", "-c", code],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=True,
            )
            self.assertIn("Validated 2 taggable file target(s) (0 error(s)", proc.stdout)
            self.assertIn("RC=0", proc.stdout)

            # Direct check on gpx_alignment helpers (including NaN elevation rejection in waypoints.csv)
            wp_csv = root / "waypoints.csv"
            wp_csv.write_text(
                "name,lat,lon,ele_ft\n"
                "Good Pass,36.06,-112.14,7200\n"
                "Bad NaN,36.07,-112.15,nan\n",
                encoding="utf-8",
            )
            wps = load_optional_waypoints(wp_csv)
            self.assertEqual(len(wps), 1)
            self.assertEqual(wps[0]["name"], "Good Pass")
            self.assertEqual(estimate_best_clock_offset_sec([], {}), (0, 0.0))
            rows, outliers = evaluate_photo_gpx_alignment(["2026-08-10"], {}, {}, outlier_ft=250.0)
            self.assertEqual((len(rows), len(outliers), rows[0]["gpx_filename"]), (1, 0, None))

    def test_init_shared_templates_match_examples_and_telemetry_db_exports_clean(self) -> None:
        """Verify cairn init shared/*.yml files match examples/*.example.yml and telemetry_db drops unused re-exports."""
        for pruned_sym in ("dt_to_utc_ms", "iso_to_utc_ms", "utc_ms_to_dt", "utc_ms_to_iso"):
            self.assertNotIn(pruned_sym, telemetry_db.__all__)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy2(REPO_ROOT / "config.yml", root / "config.yml")
            rc, _, err = run_cli_quiet(["init", "2026-08_init-parity", "--config", str(root / "config.yml")])
            self.assertEqual(rc, 0, err)

            gen_user = load_yaml_mapping(root / "shared" / "user.yml")
            gen_ath = load_yaml_mapping(root / "shared" / "athlete_profile.yml")
            gen_cat = load_yaml_mapping(root / "shared" / "food_catalog.yml")
            gen_tzw = load_yaml_mapping(root / "shared" / "timezone_windows.yml")

            ex_user = load_yaml_file(REPO_ROOT / "examples" / "user.example.yml")
            ex_ath = load_yaml_file(REPO_ROOT / "examples" / "athlete_profile.example.yml")
            ex_cat = load_yaml_file(REPO_ROOT / "examples" / "food_catalog.example.yml")

            self.assertEqual(gen_user, ex_user)
            self.assertEqual(gen_ath, ex_ath)
            self.assertEqual(gen_cat, ex_cat)
            self.assertEqual(gen_tzw, {"timezone_windows": []})

            # Generated workspace + shared templates must load cleanly under strict load_config validation
            cfg = load_config(root / "config.yml", trip="2026-08_init-parity", require_trip=True)
            self.assertEqual(cfg.trip_slug, "2026-08_init-parity")

    def test_load_filtered_gpx_tracks_and_pipeline_with_paths_ratchet(self) -> None:
        """Verify load_filtered_gpx_tracks honors --day/--all/default_days and zero nested paths=replace remain in pipeline/."""
        self.assertTrue(is_annotated_gpx_filename("Day01_annotated.gpx"))
        self.assertTrue(is_annotated_gpx_filename("trip_annotated.gpx"))
        self.assertFalse(is_annotated_gpx_filename("2026-08-10_hike.gpx"))

        for pipe_py in sorted((REPO_ROOT / "src/cairn_log/pipeline").glob("*.py")):
            rel = pipe_py.relative_to(REPO_ROOT).as_posix()
            txt = pipe_py.read_text(encoding="utf-8")
            self.assertNotIn("paths=replace(", txt, f"Nested paths=replace found in {rel}")
            tree = ast.parse(txt, filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module == "cairn_log.core.trip_plan":
                    imported = {a.name for a in node.names}
                    self.assertTrue(
                        imported.isdisjoint({"select_date_strings", "select_target_days"}),
                        f"{rel} imports day selectors via trip_plan instead of zero-PIL day_selectors",
                    )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy2(REPO_ROOT / "config.yml", root / "config.yml")
            tdir = root / "trips" / "2026-08_filter"
            (tdir / "gpx").mkdir(parents=True)
            (tdir / "trip.yml").write_text(
                'trip:\n  timezone: "UTC"\n  default_days: ["2"]\n',
                encoding="utf-8",
            )
            cfg_empty = load_config(root / "config.yml", trip="2026-08_filter", require_trip=True)

            # Empty directory: returns [] by default, raises FileNotFoundError when require_tracks=True,
            # and still rejects contradictory day_args + run_all with ValueError
            self.assertEqual(load_filtered_gpx_tracks(cfg_empty), [])
            with self.assertRaises(FileNotFoundError):
                load_filtered_gpx_tracks(cfg_empty, require_tracks=True)
            with self.assertRaises(ValueError):
                load_filtered_gpx_tracks(cfg_empty, day_args=["1"], run_all=True)

            write_synthetic_gpx(
                tdir / "gpx" / "2026-08-10.gpx",
                datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc),
                [(36.06, -112.14, 2000.0), (36.07, -112.15, 2050.0)],
            )
            write_synthetic_gpx(
                tdir / "gpx" / "2026-08-11.gpx",
                datetime(2026, 8, 11, 15, 0, tzinfo=timezone.utc),
                [(36.07, -112.15, 2050.0), (36.08, -112.16, 2100.0)],
            )
            # Annotated GPX exports in gpx_dir must be ignored automatically
            write_synthetic_gpx(
                tdir / "gpx" / "Day01_annotated.gpx",
                datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc),
                [(36.06, -112.14, 2000.0), (36.07, -112.15, 2050.0)],
            )

            cfg = load_config(root / "config.yml", trip="2026-08_filter", require_trip=True)
            self.assertEqual([t["date_local"] for t in load_filtered_gpx_tracks(cfg)], ["2026-08-11"])
            self.assertEqual(
                [t["date_local"] for t in load_filtered_gpx_tracks(cfg, day_args=["1"])],
                ["2026-08-10"],
            )
            self.assertEqual(
                [t["date_local"] for t in load_filtered_gpx_tracks(cfg, run_all=True)],
                ["2026-08-10", "2026-08-11"],
            )

    def test_journal_single_pass_bearings_panoramic_sweeps_and_duplicate_filename_link_local(self) -> None:
        """Verify 1 Image.open per photo, panoramic bearing_sweep_deg in journal/app.js, and 2-camera link-local slots."""
        self.assertEqual(rational_to_float((360, 2)), 180.0)
        self.assertIsNone(rational_to_float((10, 0)))
        self.assertIsNone(rational_to_float(True))

        app_js = (REPO_ROOT / "src/cairn_log/assets/journal/app.js").read_text(encoding="utf-8")
        self.assertIn("function mediaItemToken(m)", app_js)
        self.assertIn("m.bearing_sweep_deg", app_js)
        self.assertIn("function buildWedgePolygon(lat, lng, bearingDeg, sweepDeg, radiusMeters)", app_js)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy2(REPO_ROOT / "config.yml", root / "config.yml")
            tdir = root / "trips" / "2026-10-31_two-cam"
            cam_a = root / "cam_a"
            cam_b = root / "cam_b"
            (tdir / "gpx").mkdir(parents=True)
            (tdir / "descriptions").mkdir(parents=True)
            cam_a.mkdir()
            cam_b.mkdir()

            (tdir / "trip.yml").write_text(
                'trip:\n  timezone: "America/Denver"\njournal:\n  media_mode: "link-local"\n',
                encoding="utf-8",
            )
            (tdir / "sources.yml").write_text(
                f'directories:\n  - "{cam_a.as_posix()}"\n  - "{cam_b.as_posix()}"\n',
                encoding="utf-8",
            )
            write_synthetic_gpx(
                tdir / "gpx" / "2026-10-31.gpx",
                datetime(2026, 10, 31, 16, 0, tzinfo=timezone.utc),
                [(36.06, -112.14, 2000.0), (36.08, -112.12, 2150.0)],
            )
            write_synthetic_gpx(
                tdir / "gpx" / "2026-11-01.gpx",
                datetime(2026, 11, 1, 17, 0, tzinfo=timezone.utc),
                [(36.08, -112.12, 2150.0), (36.10, -112.10, 2300.0)],
            )

            # Same basename IMG_0001.jpg in two separate camera folders on Day 1 + panoramic caption on Day 2
            make_geotagged_jpg(
                cam_a / "IMG_0001.jpg", "2026:10:31 10:02:00", 36.061, -112.139, tz_offset="-06:00", bearing_deg=95.0
            )
            make_geotagged_jpg(
                cam_b / "IMG_0001.jpg", "2026:10:31 10:06:00", 36.065, -112.135, tz_offset="-06:00", bearing_deg=None
            )
            make_geotagged_jpg(
                cam_a / "IMG_0200.jpg", "2026:11-01 10:05:00".replace("11-01", "11:01"), 36.085, -112.115, tz_offset="-07:00", bearing_deg=None
            )

            (tdir / "descriptions" / "Day02_01_descriptions.md").write_text(
                "---\nunit: Day02_01\ntitle: Rim Sweep\n---\n## Story\nPanorama.\n## Media\n"
                "- `IMG_0200.jpg`: Wide overlook panning from WNW to NNE across the gorge.\n",
                encoding="utf-8",
            )

            cfg = load_config(root / "config.yml", trip="2026-10-31_two-cam", require_trip=True)
            open_counts: dict[str, int] = {}
            orig_open = Image.open

            def counting_open(fp: object, *args: object, **kwargs: object) -> Image.Image:
                """Record Image.open invocations by resolved POSIX path during journal compilation."""
                if isinstance(fp, (str, Path)):
                    key = Path(fp).resolve().as_posix()
                    open_counts[key] = open_counts.get(key, 0) + 1
                return orig_open(fp, *args, **kwargs)  # type: ignore[arg-type]

            with patch("PIL.Image.open", side_effect=counting_open):
                payload, jobs = compile_journal_trip_data(cfg)

            # Each master photo must be opened once during compile_journal_trip_data (no second-pass reopen)
            self.assertEqual(open_counts[cam_a.joinpath("IMG_0001.jpg").resolve().as_posix()], 1)
            self.assertEqual(open_counts[cam_b.joinpath("IMG_0001.jpg").resolve().as_posix()], 1)
            self.assertEqual(open_counts[cam_a.joinpath("IMG_0200.jpg").resolve().as_posix()], 1)
            self.assertEqual(payload["tz_label"], "MDT/MST")

            # Verify panoramic caption sweep angle (114.0 deg) is preserved in payload
            d2_m0 = payload["days"][1]["units"][0]["media"][0]
            self.assertEqual(d2_m0["bearing_source"], "caption")
            self.assertAlmostEqual(d2_m0["bearing_sweep_deg"], 114.0, places=1)

            # Verify link-local bundle rewrites BOTH duplicate IMG_0001.jpg entries to valid distinct files on disk
            jdir = tdir / "output" / "_journal"
            write_journal_bundle(payload, jobs, jdir, cfg)
            raw_js = (jdir / "data" / "trip_data.js").read_text(encoding="utf-8").strip()
            td = json.loads(raw_js[len("window.CAIRN_TRIP = ") : -1])
            m0, m1 = td["days"][0]["units"][0]["media"]
            self.assertEqual((m0["slot"], m1["slot"]), (1, 2))
            self.assertNotEqual(m0["full"], m1["full"])
            self.assertTrue((jdir / m0["full"]).is_file(), m0["full"])
            self.assertTrue((jdir / m1["full"]).is_file(), m1["full"])
            self.assertIn("cam_a/IMG_0001.jpg", m0["full"])
            self.assertIn("cam_b/IMG_0001.jpg", m1["full"])

    def test_cartographic_mercator_px_consolidation_and_excel_workbook_close_guard(self) -> None:
        """Verify map_*.py use shared mercator_to_px/px_to_mercator and build_trip_excel_workbook closes Workbook."""
        for map_rel in (
            "src/cairn_log/renderers/map_cards.py",
            "src/cairn_log/renderers/map_clustering.py",
            "src/cairn_log/renderers/map_contours.py",
            "src/cairn_log/renderers/map_decorations.py",
        ):
            src = (REPO_ROOT / map_rel).read_text(encoding="utf-8")
            self.assertNotIn("/ span_x *", src, f"Inline Mercator->px formula remained in {map_rel}")
            self.assertIn("mercator_to_px", src, map_rel)

        import openpyxl

        close_calls = 0
        orig_close = openpyxl.Workbook.close

        def spy_close(self_wb: openpyxl.Workbook) -> None:
            """Count openpyxl Workbook.close invocations across normal and error exits."""
            nonlocal close_calls
            close_calls += 1
            orig_close(self_wb)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy2(REPO_ROOT / "config.yml", root / "config.yml")
            tdir = root / "trips" / "2026-10-31_xl"
            (tdir / "gpx").mkdir(parents=True)
            (tdir / "trip.yml").write_text('trip:\n  timezone: "America/Denver"\n', encoding="utf-8")
            write_synthetic_gpx(
                tdir / "gpx" / "2026-10-31.gpx",
                datetime(2026, 10, 31, 16, 0, tzinfo=timezone.utc),
                [(36.06, -112.14, 2000.0), (36.07, -112.15, 2050.0)],
            )
            write_synthetic_gpx(
                tdir / "gpx" / "2026-11-01.gpx",
                datetime(2026, 11, 1, 17, 0, tzinfo=timezone.utc),
                [(36.07, -112.15, 2050.0), (36.08, -112.16, 2100.0)],
            )
            cfg = load_config(root / "config.yml", trip="2026-10-31_xl", require_trip=True)
            tracks = load_filtered_gpx_tracks(cfg)

            with patch.object(openpyxl.Workbook, "close", spy_close):
                out_xl = tdir / "output" / "gpx_tracks.xlsx"
                build_trip_excel_workbook(cfg, tracks, out_xl)
                self.assertEqual(close_calls, 1)

                # Even if wb.save raises OSError, try/finally must invoke wb.close()
                with (
                    patch.object(openpyxl.Workbook, "save", side_effect=OSError("disk full")),
                    self.assertRaises(OSError),
                ):
                    build_trip_excel_workbook(cfg, tracks, out_xl)
                self.assertEqual(close_calls, 2)


    def test_story_unit_log_dp_isolation_and_generic_trk_name_fallback(self) -> None:
        """Verify logarithmic-time DP chapters, 3-item large-gap isolation, and onX timestamp <trk><name> fallback."""
        from datetime import timedelta
        from cairn_log.core.gpx_io import load_gpx_file
        from cairn_log.core.trip_plan import build_trip_plan
        import gpxpy.gpx

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy2(REPO_ROOT / "config.yml", root / "config.yml")
            tdir = root / "trips" / "2026-11-22_canyon-dp"
            (tdir / "gpx").mkdir(parents=True)
            (tdir / "photos").mkdir(parents=True)
            (tdir / "trip.yml").write_text('trip:\n  timezone: "UTC-07:00"\n', encoding="utf-8")

            t0 = datetime(2026, 11, 22, 15, 0, tzinfo=timezone.utc)  # 08:00 UTC-07:00
            doc = gpxpy.gpx.GPX()
            doc.creator = "onX Backcountry"
            trk = gpxpy.gpx.GPXTrack(name="Track 11/22/26 18:05")
            seg = gpxpy.gpx.GPXTrackSegment([
                gpxpy.gpx.GPXTrackPoint(36.060, -112.210, 2000.0, t0),
                gpxpy.gpx.GPXTrackPoint(36.065, -112.215, 1850.0, t0 + timedelta(minutes=30)),
                gpxpy.gpx.GPXTrackPoint(36.070, -112.220, 1700.0, t0 + timedelta(minutes=60)),
            ])
            trk.segments.append(seg)
            doc.tracks.append(trk)
            gpx_p = tdir / "gpx" / "onx-20261122-hermit-rest-th-to-santa-maria-spring.gpx"
            gpx_p.write_text(doc.to_xml(version="1.1"), encoding="utf-8")

            # Custom <trk><name> on a date-only filename must still be preserved
            doc_custom = gpxpy.gpx.GPX()
            trk_c = gpxpy.gpx.GPXTrack(name="Bright Angel Trail")
            trk_c.segments.append(gpxpy.gpx.GPXTrackSegment([
                gpxpy.gpx.GPXTrackPoint(36.060, -112.140, 2000.0, t0 + timedelta(days=1)),
                gpxpy.gpx.GPXTrackPoint(36.065, -112.145, 2050.0, t0 + timedelta(days=1, minutes=20)),
            ]))
            doc_custom.tracks.append(trk_c)
            custom_p = root / "2026-11-23.gpx"
            custom_p.write_text(doc_custom.to_xml(version="1.1"), encoding="utf-8")

            cfg = load_config(root / "config.yml", trip="2026-11-22_canyon-dp", require_trip=True)
            self.assertEqual(load_gpx_file(gpx_p, cfg)["route_title"], "Hermit Rest TH to Santa Maria Spring")
            self.assertEqual(load_gpx_file(custom_p, cfg)["route_title"], "Bright Angel Trail")

            # Build 44 photos:
            # - 1 PRE photo 15s before track start + 20 TRACK photos (20s apart) -> 21-item PRE+TRACK unit (no 1-item split)
            # - 18-min trail pause -> 20 TRACK/POST photos -> 20-item unit
            # - 105-min (>= 90m hard break) night gap -> 3 POST camp photos -> isolated 3-item POST unit
            tz_m7 = timezone(timedelta(hours=-7))
            t_loc0 = t0.astimezone(tz_m7)
            stamps: list[datetime] = [t_loc0 - timedelta(seconds=15)]
            for i in range(20):
                stamps.append(t_loc0 + timedelta(seconds=20 * i))
            t_u2 = stamps[-1] + timedelta(minutes=18)
            for i in range(20):
                stamps.append(t_u2 + timedelta(seconds=25 * i))
            t_u3 = stamps[-1] + timedelta(minutes=105)
            for i in range(3):
                stamps.append(t_u3 + timedelta(seconds=20 * i))

            for idx, dt_loc in enumerate(stamps, start=1):
                make_geotagged_jpg(
                    tdir / "photos" / f"IMG_{idx:03d}.jpg",
                    dt_loc.strftime("%Y:%m:%d %H:%M:%S"),
                    tz_offset="-07:00",
                    lat=36.062,
                    lon=-112.212,
                )

            plans, _ = build_trip_plan(cfg)
            self.assertEqual(len(plans), 1)
            self.assertEqual(plans[0]["gpx"]["route_title"], "Hermit Rest TH to Santa Maria Spring")
            self.assertEqual([u["count"] for u in plans[0]["units"]], [21, 20, 3])
            self.assertEqual(plans[0]["units"][0]["phase_str"], "PRE+TRACK")
            self.assertEqual(plans[0]["units"][2]["phase_str"], "POST")


    def test_synth_ordinal_day_ignores_out_of_range_timeline_and_external_out_dir_skips_receipt(self) -> None:
        """Verify synth --day 1 ignores pre-trip Timeline.json dates and external --out-dir skips _resolved_config.yml."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "config.yml"
            shutil.copy2(REPO_ROOT / "config.yml", cfg_path)
            (root / "shared").mkdir()

            # Multi-year shared/Timeline.json containing a 2025-02-17 date outside the 2026-11-22..2026-11-23 trip range
            timeline_payload = {
                "semanticSegments": [
                    {
                        "startTime": "2025-02-17T16:00:00Z",
                        "endTime": "2025-02-17T17:00:00Z",
                        "timelinePath": [
                            {"point": "30.2672°, -97.7431°", "time": "2025-02-17T16:10:00Z"},
                            {"point": "30.2700°, -97.7400°", "time": "2025-02-17T16:40:00Z"},
                        ],
                    },
                    {
                        "startTime": "2026-11-22T16:00:00Z",
                        "endTime": "2026-11-22T17:00:00Z",
                        "timelinePath": [
                            {"point": "36.0610°, -112.2110°", "time": "2026-11-22T16:15:00Z"},
                        ],
                    },
                ]
            }
            (root / "shared" / "Timeline.json").write_text(json.dumps(timeline_payload), encoding="utf-8")

            photos_dir = root / "master_photos"
            photos_dir.mkdir()
            make_geotagged_jpg(photos_dir / "D1_A.jpg", "2026:11:22 09:00:00", 36.060, -112.210, tz_offset="-07:00")
            make_geotagged_jpg(photos_dir / "D1_B.jpg", "2026:11:22 10:00:00", 36.062, -112.212, tz_offset="-07:00")

            rc_i, _, err_i = run_cli_quiet([
                "init", "2026-11-22_synth-iso",
                "--config", str(cfg_path),
                "--timezone", "UTC-07:00",
                "--start-date", "2026-11-22",
                "--end-date", "2026-11-23",
                "--source-folder", str(photos_dir),
            ])
            self.assertEqual(rc_i, 0, err_i)
            tdir = root / "trips" / "2026-11-22_synth-iso"

            scratch_out = root / "scratch_synth_gpx"
            rc_s, out_s, err_s = run_cli_quiet([
                "synth", "--config", str(cfg_path), "--trip", "2026-11-22_synth-iso",
                "--day", "1", "--mode", "breadcrumb", "--offline", "--force",
                "--out-dir", str(scratch_out),
            ])
            self.assertEqual(rc_s, 0, err_s)
            self.assertIn("synth-20261122-synthesized-route.gpx", out_s)
            self.assertTrue((scratch_out / "synth-20261122-synthesized-route.gpx").is_file())
            self.assertFalse((scratch_out / "synth-20250217-synthesized-route.gpx").exists())
            self.assertFalse((tdir / "output" / "_resolved_config.yml").exists())

            # Canonical synth into trips/<slug>/gpx DOES record output/_resolved_config.yml
            rc_s2, _, err_s2 = run_cli_quiet([
                "synth", "--config", str(cfg_path), "--trip", "2026-11-22_synth-iso",
                "--day", "1", "--mode", "breadcrumb", "--offline",
            ])
            self.assertEqual(rc_s2, 0, err_s2)
            self.assertTrue((tdir / "gpx" / "synth-20261122-synthesized-route.gpx").is_file())
            self.assertTrue((tdir / "output" / "_resolved_config.yml").is_file())


    def test_unit_map_tagging_allows_2200_char_story_while_omitting_oversized_legacy_iptc(self) -> None:
        """Verify 2,001..2,200-char ## Story passes cairn tag with unit map present and omits oversized IPTC fields."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "config.yml"
            shutil.copy2(REPO_ROOT / "config.yml", cfg_path)
            tdir = root / "trips" / "2026-11-22_map-story-cap"
            unit_dir = tdir / "output" / "2026-11-22" / "Day01_01"
            maps_dir = tdir / "output" / "2026-11-22" / "_maps"
            desc_dir = tdir / "descriptions"
            unit_dir.mkdir(parents=True)
            maps_dir.mkdir(parents=True)
            desc_dir.mkdir(parents=True)

            (tdir / "trip.yml").write_text('trip:\n  timezone: "UTC"\n', encoding="utf-8")
            (unit_dir / "IMG_01.jpg").write_bytes(b"jpeg-photo")
            (maps_dir / "Day01_01_map.jpg").write_bytes(b"jpeg-unit-map")

            story_2150 = "S" * 2150  # <= 2,200 instagram_max_chars, > 2,000 iptc_max_bytes
            title_58 = "T" * 58      # <= 64 bytes on photo, > 64 bytes when "Day01_01 — " is prepended on unit map
            (desc_dir / "Day01_01_descriptions.md").write_text(
                f"---\nunit: Day01_01\ntitle: {title_58}\nexpected_count: 1\ntags: ['#canyon']\n---\n\n"
                f"## Story\n{story_2150}\n\n## Media\n1. `IMG_01.jpg` — Short photo caption.\n",
                encoding="utf-8",
            )

            captured: list[dict] = []
            with (
                patch("cairn_log.pipeline.tagger.resolve_exiftool_binary", return_value=Path("/usr/bin/exiftool")),
                patch("cairn_log.pipeline.tagger.run_exiftool_batch", side_effect=lambda _b, recs: (captured.extend(recs), "ok")[1]),
            ):
                rc, out, err = run_cli_quiet(["tag", "--config", str(cfg_path), "--trip", "2026-11-22_map-story-cap"])
            self.assertEqual(rc, 0, out + err)
            self.assertEqual(len(captured), 2)

            photo_rec = next(r for r in captured if str(r["SourceFile"]).endswith("IMG_01.jpg"))
            map_rec = next(r for r in captured if str(r["SourceFile"]).endswith("Day01_01_map.jpg"))

            # Photo caption (<= 2,000 B) and title (58 B <= 64 B) retain full IPTC + XMP + EXIF fields
            self.assertEqual(photo_rec["IPTC:Caption-Abstract"], "Short photo caption.")
            self.assertEqual(photo_rec["IPTC:ObjectName"], title_58)

            # Unit map (2,150 B story, >64 B prefixed title) gets full XMP/EXIF fields and omits truncating IPTC fields
            self.assertEqual(map_rec["XMP-dc:Description"], story_2150)
            self.assertEqual(map_rec["EXIF:ImageDescription"], story_2150)
            self.assertEqual(map_rec["EXIF:XPComment"], story_2150)
            self.assertNotIn("IPTC:Caption-Abstract", map_rec)
            self.assertTrue(str(map_rec["XMP-dc:Title"]).startswith("Day01_01 — "))
            self.assertNotIn("IPTC:ObjectName", map_rec)
            self.assertEqual(map_rec["IPTC:Keywords"], ["#canyon"])
            self.assertEqual(map_rec["IPTC:CodedCharacterSet"], "UTF8")


    def test_govee_non_utc_export_timezone_ignores_timeline_and_shared_travel_windows(self) -> None:
        """Verify non-UTC weather.export_timezone ignores Timeline.json & timezone_windows.yml while CGM honors them."""
        from cairn_log.core.ingest import ingest_telemetry_sources
        from cairn_log.core.telemetry_db import TelemetryDB
        from cairn_log.domain.telemetry_models import utc_ms_to_iso

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "config.yml"
            shutil.copy2(REPO_ROOT / "config.yml", cfg_path)
            (root / "shared").mkdir()

            # Both sensors exported at home in America/New_York (EST = UTC-05:00 in Nov),
            # while user traveled to UTC-07:00 on 2026-11-24 per Timeline.json and timezone_windows.yml.
            (root / "shared" / "user.yml").write_text(
                'weather:\n  export_timezone: "America/New_York"\n'
                'biometrics:\n  libreview:\n    home_timezone: "America/New_York"\n',
                encoding="utf-8",
            )
            (root / "shared" / "timezone_windows.yml").write_text(
                'timezone_windows:\n'
                '  - start: "2026-11-22"\n'
                '    end: "2026-11-29"\n'
                '    timezone: "UTC-07:00"\n',
                encoding="utf-8",
            )
            (root / "shared" / "Timeline.json").write_text(
                json.dumps({
                    "semanticSegments": [{
                        "startTime": "2026-11-22T00:00:00Z",
                        "endTime": "2026-11-29T23:59:00Z",
                        "startTimeTimezoneUtcOffsetMinutes": -420,
                        "endTimeTimezoneUtcOffsetMinutes": -420,
                    }]
                }),
                encoding="utf-8",
            )

            # Govee CSV exported in EST (16:02 EST == 21:02Z == 14:02 UTC-07:00) + boundary hour 2026-11-29 23:30..2026-11-30 00:30
            govee_csv = root / "thermo_hygro_b.csv"
            govee_csv.write_text(
                "Timestamp,Temperature_Fahrenheit,Relative_Humidity\n"
                "2026-11-24 16:02:00,103.6,23.5\n"
                "2026-11-29 23:30:00,50.0,45.0\n"
                "2026-11-30 00:30:00,49.0,46.0\n",
                encoding="utf-8",
            )
            # LibreView CGM recorded in local travel clock (14:02 UTC-07:00 == 21:02Z)
            cgm_csv = root / "libreview_glucose_20261201.csv"
            cgm_csv.write_text(
                "Glucose Data,Generated,2026-12-01\n"
                "Device,Serial Number,Device Timestamp,Record Type,Historic Glucose mg/dL,Scan Glucose mg/dL\n"
                "Libre 3,SN1,11-24-2026 02:02 PM,0,212,\n",
                encoding="utf-8",
            )

            cfg = load_config(cfg_path, require_trip=False)
            ingest_telemetry_sources(cfg, sources=[govee_csv, cgm_csv])

            with TelemetryDB(cfg.paths.shared_telemetry_db, create=False) as db:
                wx_rows = db.query_weather_samples(device_ids=["b"])
                cgm_rows = db.query_bio_samples(metrics=["glucose_mg_dl"])

            self.assertEqual(len(wx_rows), 3)
            self.assertEqual(utc_ms_to_iso(wx_rows[0].ts_ms), "2026-11-24T21:02:00Z")
            self.assertEqual(utc_ms_to_iso(cgm_rows[0].ts_ms), "2026-11-24T21:02:00Z")


    def test_baseline_cartography_defaults_esri_topo_hybrid_1600x1200_and_auto_minor_contours(self) -> None:
        """Verify esri_topo_hybrid, 1600x1200, min_unit_span_mi=0.35, auto canyon minor contours, and unit legend."""
        from dataclasses import replace
        import matplotlib.pyplot as plt
        import numpy as np
        from cairn_log.config import CairnConfig
        from cairn_log.renderers.map_contours import draw_dem_contours
        from cairn_log.services.tiles import ESRI_IMAGERY_LAYER, resolve_basemap_preset

        cfg = CairnConfig()
        self.assertEqual(cfg.maps.basemap, "esri_topo_hybrid")
        self.assertEqual((cfg.maps.width_px, cfg.maps.height_px), (1600, 1200))
        self.assertAlmostEqual(cfg.maps.min_unit_span_mi, 0.35)

        preset = resolve_basemap_preset("Esri.TopoHybrid")
        self.assertEqual(preset.name, "esri_topo_hybrid")
        self.assertEqual(preset.layers, (ESRI_IMAGERY_LAYER,))
        self.assertTrue(preset.supports_usgs_contours)
        self.assertEqual(preset.attribution, "Basemap: Esri World Imagery + USGS 3DEP Contours & GNIS")

        # 4,500-ft relief canyon DEM must draw minor + index contours in 'auto' (both overview & unit), index-only in 'index'
        dem_ft = np.linspace(2500.0, 7000.0, 64 * 64, dtype=np.float64).reshape(64, 64)
        bounds = (-12_492_000.0, -12_484_000.0, 4_304_000.0, 4_310_000.0)
        fig, ax_auto = plt.subplots()
        fig2, ax_idx = plt.subplots()
        try:
            draw_dem_contours(ax_auto, dem_ft, bounds, 1474, 646, cfg, is_overview=True)
            cfg_idx = replace(cfg, maps=replace(cfg.maps, contour_mode="index"))
            draw_dem_contours(ax_idx, dem_ft, bounds, 1474, 646, cfg_idx, is_overview=True)
            self.assertGreater(len(ax_auto.collections) + len(ax_auto.artists), len(ax_idx.collections) + len(ax_idx.artists))
        finally:
            plt.close(fig)
            plt.close(fig2)


if __name__ == "__main__":
    unittest.main()
