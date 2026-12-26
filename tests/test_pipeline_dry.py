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


if __name__ == "__main__":
    unittest.main()
