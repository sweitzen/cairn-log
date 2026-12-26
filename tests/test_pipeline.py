"""
cairn-log :: End-to-End CLI Pipeline & Standalone NAS Archival Tests
====================================================================

Verifies all remaining CLI subcommands and cross-stage invariants:
  1. ``cairn init`` (``--force`` vs. ``--overwrite``), ``cairn status``
     (including single-line graceful ``[CONFIG ERROR: ...]`` handling), and
     ``cairn clean-cache``
  2. ``cairn synth --offline`` and ``cairn check --day`` (including spatial
     outlier formatting with ``nearest_gap_sec``)
  3. ``cairn weather``, ``cairn biometrics`` (including ``--csv-out`` wide
     export), and ``cairn excel`` (local-only ``.xlsx`` build by default)
  4. ``cairn units`` (``exclude_files``, ``field_notes.md`` privacy,
     ``--summary-input``), ``cairn sync-splits``, and ``cairn bundle`` /
     ``cairn unbundle`` (with path-traversal protection)
  5. ``cairn maps --offline --export-gpx`` and ``cairn tag`` (``--validate-only``
     and mocked ExifTool batch write including ``Day01_overview_map.jpg``)
  6. ``cairn archive`` standalone NAS round-trip after deleting ``shared/`` and
     wiping disposable ``output/``
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import openpyxl
from PIL import Image, TiffImagePlugin

from tests.helpers import (
    REPO_ROOT,
    ensure_gpxpy_available,
    make_geotagged_jpg,
    run_cli_quiet,
    write_synthetic_gpx,
)

from cairn_log.config import load_config
from cairn_log.core.bearings import extract_exif_bearing
from cairn_log.core.media_io import extract_media_item
from cairn_log.core.photo_sources import match_exclude_pattern, resolve_photo_sources
from cairn_log.core.telemetry_db import TelemetryDB
from cairn_log.domain.telemetry_models import (
    BioSampleRow,
    BioSleepRow,
    BioStepRow,
    WeatherRow,
    dt_to_utc_ms,
)
from cairn_log.core.trip_plan import build_trip_plan, scan_localized_media, sync_day_plan_with_output

ensure_gpxpy_available()


class TestPipelineEndToEnd(unittest.TestCase):
    """End-to-end CLI integration tests across workspace, telemetry, maps, tagging, and NAS archival."""

    def test_init_force_vs_overwrite_status_graceful_error_and_clean_cache(self) -> None:
        """Verify cairn init --force vs --overwrite, status single-line config error, and clean-cache."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.yml").write_text((REPO_ROOT / "config.yml").read_text(encoding="utf-8"), encoding="utf-8")

            code1, _, err1 = run_cli_quiet([
                "init", "2026-07_basin-trek",
                "--config", str(root / "config.yml"),
                "--title", "Basin Trek",
                "--timezone", "America/Denver",
            ])
            self.assertEqual(code1, 0, err1)

            trip_yml = root / "trips" / "2026-07_basin-trek" / "trip.yml"
            self.assertTrue(trip_yml.is_file())
            self.assertTrue((root / "shared" / "athlete_profile.yml").is_file())

            # Custom edit in trip.yml must be preserved by --force and replaced only by --overwrite
            custom_marker = "# CUSTOM_USER_SETTING_MARKER\n"
            trip_yml.write_text(custom_marker + trip_yml.read_text(encoding="utf-8"), encoding="utf-8")
            (root / "trips" / "2026-07_basin-trek" / "field_notes.md").unlink()

            code_nf, _, _ = run_cli_quiet([
                "init", "2026-07_basin-trek", "--config", str(root / "config.yml"),
            ])
            self.assertEqual(code_nf, 2)

            code_force, _, err_f = run_cli_quiet([
                "init", "2026-07_basin-trek", "--config", str(root / "config.yml"), "--force",
            ])
            self.assertEqual(code_force, 0, err_f)
            self.assertIn(custom_marker, trip_yml.read_text(encoding="utf-8"))
            self.assertTrue((root / "trips" / "2026-07_basin-trek" / "field_notes.md").is_file())

            code_ow, _, err_ow = run_cli_quiet([
                "init", "2026-07_basin-trek", "--config", str(root / "config.yml"), "--overwrite",
            ])
            self.assertEqual(code_ow, 0, err_ow)
            self.assertNotIn(custom_marker, trip_yml.read_text(encoding="utf-8"))

            # Add a second broken trip workspace and verify `cairn status` stays clean without crashing
            broken_dir = root / "trips" / "2026-09_broken-trip"
            broken_dir.mkdir(parents=True)
            (broken_dir / "trip.yml").write_text("maps:\n  contour_mode: \"invalid_choice\"\n", encoding="utf-8")

            st_code, st_out, st_err = run_cli_quiet([
                "status", "--config", str(root / "config.yml"), "--trips-dir", str(root / "trips"),
            ])
            self.assertEqual(st_code, 0, st_err)
            self.assertIn("2026-07_basin-trek", st_out)
            self.assertIn("photo sources : 0 directories configured", st_out)
            self.assertIn("2026-09_broken-trip [CONFIG ERROR:", st_out)

            # Seed dummy cache artifacts and purge via clean-cache
            cache_tile = root / ".cache" / "tiles" / "12" / "100" / "200.png"
            cache_tile.parent.mkdir(parents=True, exist_ok=True)
            cache_tile.write_bytes(b"PNG")
            cc_code, cc_out, _ = run_cli_quiet(["clean-cache", "--config", str(root / "config.yml"), "--all"])
            self.assertEqual(cc_code, 0)
            self.assertIn("Removed", cc_out)
            self.assertFalse(cache_tile.exists())

            # Remove broken trip and verify `cairn init` starter food_catalog.yml + fuel_log.yml keys work in `cairn energy`
            shutil.rmtree(broken_dir)
            init_trip = root / "trips" / "2026-07_basin-trek"
            write_synthetic_gpx(
                init_trip / "gpx" / "onx-20260715-basin.gpx",
                datetime(2026, 7, 15, 14, 0, tzinfo=timezone.utc),
                [(37.750 + i * 0.002, -107.650 + i * 0.002, 2600.0 + i * 30.0) for i in range(5)],
                step_minutes=20.0,
            )
            fuel_p = init_trip / "fuel_log.yml"
            fuel_p.write_text(
                fuel_p.read_text(encoding="utf-8").replace(
                    "days: {}",
                    "days:\n  \"2026-07-15\":\n    intake:\n      - item: \"trail_meal_pouch\"\n        qty: 1.0\n",
                ),
                encoding="utf-8",
            )
            en_init_c, _, en_init_e = run_cli_quiet([
                "energy", "--config", str(root / "config.yml"), "--trip", "2026-07_basin-trek",
            ])
            self.assertEqual(en_init_c, 0, en_init_e)
            en_md_txt = (init_trip / "output" / "_energy_log.md").read_text(encoding="utf-8")
            # Starter pack: 18.0 base + 0.5 container + 2.0L water (~4.41 lb) + 163g pouch (~0.36 lb) > 22.5 lb
            self.assertIn("650 kcal", en_md_txt)
            self.assertIn("23.27 lb", en_md_txt)

            # Nested subcommands accept --trip and --config AFTER the nested subcommand token
            sc_nest_c, _, sc_nest_e = run_cli_quiet([
                "energy", "scenario", "--pack-delta-lb", "4.0",
                "--config", str(root / "config.yml"), "--trip", "2026-07_basin-trek",
            ])
            self.assertEqual(sc_nest_c, 0, sc_nest_e)
            sw_nest_c, _, sw_nest_e = run_cli_quiet([
                "energy", "sweep", "--param", "pack_delta_lb=-4:4:4",
                "--config", str(root / "config.yml"), "--trip", "2026-07_basin-trek",
            ])
            self.assertEqual(sw_nest_c, 0, sw_nest_e)

    def test_synth_and_check_day_filtering_with_spatial_outlier(self) -> None:
        """Verify cairn synth --offline and cairn check --day outlier reporting."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.yml").write_text((REPO_ROOT / "config.yml").read_text(encoding="utf-8"), encoding="utf-8")
            photos = root / "photos"
            make_geotagged_jpg(photos / "IMG_01.jpg", "2026:08:10 09:00:00", 37.7500, -107.6500, tz_offset="+00:00")
            make_geotagged_jpg(photos / "IMG_02.jpg", "2026:08:10 09:30:00", 37.7540, -107.6460, tz_offset="+00:00")
            make_geotagged_jpg(photos / "IMG_03.jpg", "2026:08:11 10:00:00", 37.7600, -107.6400, tz_offset="+00:00")

            run_cli_quiet([
                "init", "2026-08_synth-check",
                "--config", str(root / "config.yml"),
                "--timezone", "UTC",
                "--source-folder", str(photos),
            ])

            synth_trip = root / "trips" / "2026-08_synth-check"
            (synth_trip / "trip.yml").write_text(
                'trip:\n  timezone: "UTC"\nphoto_gpx:\n  include_stop_waypoints: true\n',
                encoding="utf-8",
            )
            s_code, s_out, s_err = run_cli_quiet([
                "synth", "--config", str(root / "config.yml"), "--offline", "--day", "2026-08-10",
            ])
            self.assertEqual(s_code, 0, s_err)
            self.assertIn("synth-20260810-synthesized-route.gpx", s_out)
            gpx_txt = (synth_trip / "gpx" / "synth-20260810-synthesized-route.gpx").read_text(encoding="utf-8")
            self.assertIn("Stop 01", gpx_txt)

            # Second synth run with pre-existing GPX files in gpx/ (both synth and recorded watch GPX) succeeds cleanly
            write_synthetic_gpx(
                synth_trip / "gpx" / "garmin-20260811-watch.gpx",
                datetime(2026, 8, 11, 9, 45, tzinfo=timezone.utc),
                [(37.7600, -107.6400, 2900.0), (37.7620, -107.6380, 2920.0)],
                creator="Garmin Connect",
            )
            s2_code, s2_out, s2_err = run_cli_quiet([
                "synth", "--config", str(root / "config.yml"), "--offline",
            ])
            self.assertEqual(s2_code, 0, s2_err)
            self.assertIn("Skipping: authentic recorded GPX track already exists", s2_out)

            # Add an outlier photo 3 miles away on 2026-08-10 to exercise outlier nearest_gap_sec formatting
            make_geotagged_jpg(photos / "IMG_OUTLIER.jpg", "2026:08:10 09:15:00", 37.8100, -107.6000, tz_offset="+00:00")
            rep_out = root / "check_report.md"
            c_code, c_out, c_err = run_cli_quiet([
                "check", "--config", str(root / "config.yml"), "--day", "2026-08-10", "--out", str(rep_out),
            ])
            self.assertEqual(c_code, 0, c_err)
            self.assertIn("IMG_OUTLIER.jpg", c_out)
            self.assertIn("nearest GPX gap", c_out)
            self.assertNotIn("2026-08-11", c_out)
            self.assertTrue(rep_out.is_file())

    def test_full_pipeline_units_splits_bundle_maps_tag_excel_and_nas_archive(self) -> None:
        """Verify end-to-end weather, bio, excel, units, sync-splits, bundle, maps, tag, and archive round-trip."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.yml").write_text((REPO_ROOT / "config.yml").read_text(encoding="utf-8"), encoding="utf-8")
            photos = root / "camera_card"
            for idx in range(5):
                make_geotagged_jpg(
                    photos / f"DSC_{idx + 1:04d}.jpg",
                    f"2026:08:10 08:{10 + idx * 10:02d}:00",
                    37.7500 + idx * 0.0012,
                    -107.6500 + idx * 0.0010,
                    tz_offset="-06:00",
                )
            make_geotagged_jpg(
                photos / "REJECT_TEST.jpg",
                "2026:08:10 08:12:00",
                37.7501,
                -107.6501,
                tz_offset="-06:00",
            )

            run_cli_quiet([
                "init", "2026-08_full-expedition",
                "--config", str(root / "config.yml"),
                "--title", "Full Expedition",
                "--timezone", "America/Denver",
                "--source-folder", str(photos),
            ])
            trip_dir = root / "trips" / "2026-08_full-expedition"
            (trip_dir / "trip.yml").write_text(
                'trip:\n  timezone: "America/Denver"\nmedia:\n  exclude_files:\n    - "REJECT_*.jpg"\n',
                encoding="utf-8",
            )
            (trip_dir / "field_notes.md").write_text(
                "# Field Notes\n\n## 2026-08-10\n- [08:20 | wildlife] Marmot whistle near talus\n"
                "- [08:25 | private] Hidden stash cache note\n",
                encoding="utf-8",
            )

            t0 = datetime(2026, 8, 10, 14, 0, tzinfo=timezone.utc)
            write_synthetic_gpx(
                trip_dir / "gpx" / "garmin-20260810-hiking.gpx",
                t0,
                [(37.7500 + i * 0.0012, -107.6500 + i * 0.0010, 2900.0 + i * 22.0) for i in range(7)],
                creator="Garmin Connect",
                step_minutes=12.0,
            )

            with TelemetryDB(root / "shared" / "telemetry.sqlite", create=True) as db:
                t_ms = dt_to_utc_ms(t0)
                db.upsert_weather_samples([
                    WeatherRow("a", t_ms + m * 60_000, 56.0 + m * 0.1, 42.0) for m in range(60)
                ])
                db.upsert_bio_steps([BioStepRow(t_ms, t_ms + 3_600_000, "garmin_watch", 5100)])
                db.upsert_bio_samples([BioSampleRow(t_ms + 300_000, "garmin_watch", "hr_bpm", 136.0)])
                db.upsert_bio_sleep([BioSleepRow(t_ms - 6 * 3_600_000, t_ms - 3_600_000, "garmin_watch", "deep")])

            # Weather, biometrics (+ wide CSV), energy, and local-only Excel workbook
            wx_c, _, wx_e = run_cli_quiet(["weather", "--config", str(root / "config.yml")])
            self.assertEqual(wx_c, 0, wx_e)
            bio_csv = trip_dir / "output" / "bio_wide.csv"
            bio_c, _, bio_e = run_cli_quiet([
                "biometrics", "--config", str(root / "config.yml"), "--csv-out", str(bio_csv),
            ])
            self.assertEqual(bio_c, 0, bio_e)
            self.assertTrue(bio_csv.is_file())

            en_c, _, en_e = run_cli_quiet(["energy", "--config", str(root / "config.yml")])
            self.assertEqual(en_c, 0, en_e)

            with patch(
                "cairn_log.pipeline.gpx_excel.upload_workbook_to_google_sheet",
                return_value=("sheet_123", "https://docs.google.com/spreadsheets/d/sheet_123"),
            ) as mock_upload:
                ex_c, _, ex_e = run_cli_quiet(["excel", "--config", str(root / "config.yml"), "--hourly"])
                self.assertEqual(ex_c, 0, ex_e)
                mock_upload.assert_not_called()

                up_c, up_out, up_e = run_cli_quiet(["excel", "--config", str(root / "config.yml"), "--upload-only"])
                self.assertEqual(up_c, 0, up_e)
                self.assertIn("https://docs.google.com/spreadsheets/d/sheet_123", up_out)
                self.assertNotIn("('sheet_123'", up_out)

            xlsx_path = trip_dir / "output" / "gpx_tracks.xlsx"
            self.assertTrue(xlsx_path.is_file())
            wb = openpyxl.load_workbook(xlsx_path, read_only=True)
            try:
                self.assertIn("Summary", wb.sheetnames)
                self.assertIn("Weather_Summary", wb.sheetnames)
                self.assertIn("Weather_Hourly", wb.sheetnames)
                self.assertIn("Biometrics_Summary", wb.sheetnames)
                self.assertIn("Biometrics_Hourly", wb.sheetnames)
                self.assertIn("Energy_Summary", wb.sheetnames)
            finally:
                wb.close()

            # Units segmentation: verify REJECT_TEST.jpg excluded & [private] field note stripped by default
            u_c, _, u_e = run_cli_quiet(["units", "--config", str(root / "config.yml")])
            self.assertEqual(u_c, 0, u_e)
            u1_dir = trip_dir / "output" / "2026-08-10" / "Day01_01"
            self.assertTrue(u1_dir.is_dir())
            self.assertFalse((u1_dir / "REJECT_TEST.jpg").exists())
            manifest_txt = (trip_dir / "output" / "2026-08-10" / "_review" / "manifest.md").read_text(encoding="utf-8")
            self.assertIn("Marmot whistle", manifest_txt)
            self.assertNotIn("Hidden stash cache note", manifest_txt)

            # Manual split into Day01_02 + sync-splits
            u2_dir = trip_dir / "output" / "2026-08-10" / "Day01_02"
            u2_dir.mkdir()
            for fn in ("DSC_0004.jpg", "DSC_0005.jpg"):
                shutil.move(str(u1_dir / fn), str(u2_dir / fn))
            ss_c, _, ss_e = run_cli_quiet(["sync-splits", "--config", str(root / "config.yml")])
            self.assertEqual(ss_c, 0, ss_e)
            self.assertIn("Day01_02", (trip_dir / "output" / "2026-08-10" / "_review" / "manifest.md").read_text(encoding="utf-8"))

            # Author descriptions & day summary, test bundle / unbundle round-trip + path-traversal guard
            (trip_dir / "descriptions" / "Day01_01_description.md").write_text(
                "---\nunit: Day01_01\ndate: 2026-08-10\ntitle: Lower Talus\ntags: ['#alpine']\n---\n\n"
                "## Story\nClimbing past granite talus.\n\n## Media Captions\n"
                "1. `DSC_0001.jpg` — Creek crossing.\n"
                "2. `DSC_0002.jpg` — Looking NNE up the cirque.\n"
                "3. `DSC_0003.jpg` — Talus switchback.\n",
                encoding="utf-8",
            )
            (trip_dir / "descriptions" / "Day01_02_description.md").write_text(
                "---\nunit: Day01_02\ndate: 2026-08-10\ntitle: Upper Basin\ntags: ['#summit']\n---\n\n"
                "## Story\nTopping out at the tarn.\n\n## Media Captions\n"
                "1. `DSC_0004.jpg` — Tarn outlet.\n"
                "2. `DSC_0005.jpg` — Pass cairn.\n",
                encoding="utf-8",
            )
            (trip_dir / "descriptions" / "Day01_summary.md").write_text(
                "---\nday: Day01\ndate: 2026-08-10\ntitle: Talus to Tarn\ntags: ['#alpine']\n---\n\n"
                "## Summary\nSteady climb from creek timberline to the upper alpine tarn.\n",
                encoding="utf-8",
            )

            bundle_file = root / "desc_bundle.md"
            b_c, _, b_e = run_cli_quiet(["bundle", "--config", str(root / "config.yml"), "--out", str(bundle_file)])
            self.assertEqual(b_c, 0, b_e)
            self.assertTrue(bundle_file.is_file())
            ub_c, _, ub_e = run_cli_quiet(["unbundle", "--config", str(root / "config.yml"), "--source", str(bundle_file)])
            self.assertEqual(ub_c, 0, ub_e)

            evil_bundle = root / "evil.md"
            evil_bundle.write_text("<!-- BEGIN FILE: ../outside.md -->\nhack\n<!-- END FILE: ../outside.md -->\n", encoding="utf-8")
            evil_code, _, evil_err = run_cli_quiet([
                "unbundle", "--config", str(root / "config.yml"), "--source", str(evil_bundle),
            ])
            self.assertEqual(evil_code, 2)
            self.assertIn("outside descriptions_dir", evil_err)

            # Offline topographic map cards (testing both opentopo alias and offline_grid) + annotated GPX export
            mp_c, _, mp_e = run_cli_quiet([
                "maps", "--config", str(root / "config.yml"), "--offline", "--basemap", "opentopo", "--export-gpx",
            ])
            self.assertEqual(mp_c, 0, mp_e)
            mp_grid_c, _, mp_grid_e = run_cli_quiet([
                "maps", "--config", str(root / "config.yml"), "--offline", "--basemap", "offline_grid", "--unit", "Day01_01",
            ])
            self.assertEqual(mp_grid_c, 0, mp_grid_e)
            maps_out = trip_dir / "output" / "2026-08-10" / "_maps"
            self.assertTrue((maps_out / "Day01_overview_map.jpg").is_file())
            self.assertTrue((maps_out / "Day01_01_map.jpg").is_file())
            self.assertTrue((maps_out / "Day01_02_map.jpg").is_file())
            self.assertTrue((maps_out / "Day01_annotated.gpx").is_file())

            # Verify cairn tag returns exit code 1 and blocks ExifTool when expected_count is violated
            orig_d2_md = (trip_dir / "descriptions" / "Day01_02_description.md").read_text(encoding="utf-8")
            (trip_dir / "descriptions" / "Day01_02_description.md").write_text(
                orig_d2_md.replace("title: Upper Basin", "title: Upper Basin\nexpected_count: 9"),
                encoding="utf-8",
            )
            bad_val_c, bad_val_out, _ = run_cli_quiet([
                "tag", "--config", str(root / "config.yml"), "--validate-only",
            ])
            self.assertEqual(bad_val_c, 1)
            self.assertIn("[ERROR]", bad_val_out)
            self.assertNotIn("Day01_02: Day01_02:", bad_val_out)
            (trip_dir / "descriptions" / "Day01_02_description.md").write_text(orig_d2_md, encoding="utf-8")

            # ExifTool batch tagging (mocking binary execution to capture batch records)
            captured_records: list[dict] = []

            def fake_batch(_bin: Path, recs: list[dict]) -> str:
                """Record ExifTool JSON payload items during test execution."""
                captured_records.extend(recs)
                return "ok"

            with (
                patch("cairn_log.pipeline.tagger.resolve_exiftool_binary", return_value=Path("/usr/bin/exiftool")),
                patch("cairn_log.pipeline.tagger.run_exiftool_batch", side_effect=fake_batch),
            ):
                tg_c, _, tg_e = run_cli_quiet(["tag", "--config", str(root / "config.yml")])
                self.assertEqual(tg_c, 0, tg_e)
            # 5 photos + 2 unit maps + 1 day overview map = 8 tagged artifacts
            self.assertEqual(len(captured_records), 8)

            # Standalone NAS archival round-trip: snapshot slices, check status, delete shared/ + output/, rebuild cleanly!
            ar_c, _, ar_e = run_cli_quiet(["archive", "--config", str(root / "config.yml")])
            self.assertEqual(ar_c, 0, ar_e)
            self.assertTrue((trip_dir / "weather" / "weather_samples.csv").is_file())
            self.assertTrue((trip_dir / "biometrics" / "biometrics_steps.csv").is_file())
            self.assertTrue((trip_dir / "energy" / "resolved_energy.yml").is_file())
            self.assertTrue((trip_dir / "trip.lock.yml").is_file())

            st2_c, st2_out, st2_err = run_cli_quiet(["status", "--config", str(root / "config.yml")])
            self.assertEqual(st2_c, 0, st2_err)
            self.assertIn("photo sources : 1 directory(ies) configured", st2_out)
            self.assertIn("trip.lock=present", st2_out)

            shutil.rmtree(root / "shared")
            shutil.rmtree(trip_dir / "output")

            for rebuild_cmd in ("weather", "biometrics", "energy", "excel"):
                rb_c, _, rb_e = run_cli_quiet([rebuild_cmd, "--config", str(root / "config.yml")])
                self.assertEqual(rb_c, 0, f"{rebuild_cmd} failed from NAS archive: {rb_e}")
            self.assertTrue((trip_dir / "output" / "gpx_tracks.xlsx").is_file())

    def test_date_scoped_excludes_corrupt_exif_bearings_and_tagger_caps(self) -> None:
        """Verify date-keyed exclude_files on undated files, 0/0 EXIF guards, standalone overview tag, and IPTC caps."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.yml").write_text((REPO_ROOT / "config.yml").read_text(encoding="utf-8"), encoding="utf-8")

            # F-18a: Undated DSC_*.jpg filenames across two dates + quoted recursive: "false"
            photos = root / "flat_card"
            nested = photos / "sub"
            make_geotagged_jpg(photos / "DSC_0001.jpg", "2026:08:10 08:15:00", 37.750, -107.650, tz_offset="+00:00")
            make_geotagged_jpg(photos / "DSC_0002.jpg", "2026:08:10 08:25:00", 37.751, -107.650, tz_offset="+00:00")
            make_geotagged_jpg(photos / "DSC_0003.jpg", "2026:08:11 09:15:00", 37.760, -107.640, tz_offset="+00:00")
            make_geotagged_jpg(nested / "DSC_0004.jpg", "2026:08:11 09:25:00", 37.761, -107.640, tz_offset="+00:00")

            self.assertIsNone(match_exclude_pattern("DSC_0003.jpg", None, {"2026-08-10": ("DSC_*.jpg",)}))

            run_cli_quiet(["init", "2026-08_media-guards", "--config", str(root / "config.yml"), "--timezone", "UTC"])
            trip_dir = root / "trips" / "2026-08_media-guards"
            (trip_dir / "sources.yml").write_text(
                f'recursive: "false"\ndirectories:\n  - "{photos.as_posix()}"\n',
                encoding="utf-8",
            )
            self.assertFalse(resolve_photo_sources(trip_dir / "sources.yml").recursive)
            (trip_dir / "trip.yml").write_text(
                'trip:\n  timezone: "UTC"\nmedia:\n  exclude_files:\n    "2026-08-10":\n      - "DSC_0001.jpg"\n',
                encoding="utf-8",
            )
            cfg = load_config(root / "config.yml", trip="2026-08_media-guards", require_trip=True)
            loc = scan_localized_media(cfg.paths.photos_dir, cfg)
            self.assertEqual([it["filename"] for it in loc.items_by_date["2026-08-10"]], ["DSC_0002.jpg"])
            self.assertEqual([it["filename"] for it in loc.items_by_date["2026-08-11"]], ["DSC_0003.jpg"])
            self.assertEqual(loc.scan.unmatched_exclude_patterns, [])

            # F-18b: Zero-denominator IFDRational bearing & +99:99 OffsetTimeOriginal / 95° GPS bounds
            bad_exif_jpg = root / "bad_exif.jpg"
            im = Image.new("RGB", (24, 24), (90, 100, 110))
            exif = Image.Exif()
            exif[0x8769] = {36867: "2026:08:10 12:30:00", 36881: "+99:99"}
            exif[0x8825] = {
                1: "N",
                2: (95.0, 0.0, 0.0),
                3: "W",
                4: (107.0, 30.0, 0.0),
                17: TiffImagePlugin.IFDRational(0, 0),
            }
            im.save(bad_exif_jpg, format="JPEG", exif=exif)
            self.assertIsNone(extract_exif_bearing(bad_exif_jpg))
            item_bad = extract_media_item(bad_exif_jpg, "flat_card", cfg)
            self.assertIsNotNone(item_bad)
            if item_bad is not None:
                self.assertEqual(item_bad["time_utc"], datetime(2026, 8, 10, 12, 30, tzinfo=timezone.utc))
                self.assertIsNone(item_bad["exif_lat"])

            # F-20: Standalone Day01_overview_map.jpg tagging without unit descriptions + fatal IPTC/Story cap abort
            write_synthetic_gpx(
                trip_dir / "gpx" / "2026-08-10.gpx",
                datetime(2026, 8, 10, 8, 0, tzinfo=timezone.utc),
                [(37.750, -107.650, 2500.0), (37.755, -107.645, 2540.0)],
                step_minutes=30.0,
            )
            run_cli_quiet(["units", "--config", str(root / "config.yml")])
            maps_d = trip_dir / "output" / "2026-08-10" / "_maps"
            maps_d.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (40, 30), (20, 30, 40)).save(maps_d / "Day01_overview_map.jpg", format="JPEG")
            Image.new("RGB", (40, 30), (20, 30, 40)).save(maps_d / "Day01_01_map.jpg", format="JPEG")
            (trip_dir / "descriptions" / "Day01_summary.md").write_text(
                "---\nday: Day01\ndate: 2026-08-10\ntitle: Day One\n---\n\n## Summary\nConcise overview.\n",
                encoding="utf-8",
            )
            ov_recs: list[dict] = []
            with (
                patch("cairn_log.pipeline.tagger.resolve_exiftool_binary", return_value=Path("/usr/bin/exiftool")),
                patch("cairn_log.pipeline.tagger.run_exiftool_batch", side_effect=lambda _b, r: (ov_recs.extend(r), "ok")[1]),
            ):
                ov_c, _, ov_e = run_cli_quiet(["tag", "--config", str(root / "config.yml")])
            self.assertEqual(ov_c, 0, ov_e)
            self.assertEqual(len(ov_recs), 1)
            self.assertTrue(str(ov_recs[0]["SourceFile"]).endswith("Day01_overview_map.jpg"))

            # Oversized >2,000-byte IPTC caption or UTF-8 story must abort with exit code 1 before ExifTool runs
            (trip_dir / "descriptions" / "Day01_01_descriptions.md").write_text(
                "---\nunit: Day01_01\ntitle: Over Cap\nexpected_count: 1\n---\n\n"
                f"## Story\n{'é' * 1050}\n\n## Media\n1. `DSC_0002.jpg` — {'C' * 2100}\n",
                encoding="utf-8",
            )
            blocked_recs: list[dict] = []
            with (
                patch("cairn_log.pipeline.tagger.resolve_exiftool_binary", return_value=Path("/usr/bin/exiftool")),
                patch("cairn_log.pipeline.tagger.run_exiftool_batch", side_effect=lambda _b, r: (blocked_recs.extend(r), "ok")[1]),
            ):
                cap_c, cap_out, _ = run_cli_quiet(["tag", "--config", str(root / "config.yml")])
            self.assertEqual(cap_c, 1)
            self.assertEqual(blocked_recs, [])
            self.assertIn("IPTC ceiling", cap_out)

    def test_units_rerun_pruning_unbundle_validation_check_synth_and_workspace_guards(self) -> None:
        """Verify units exclude pruning, unbundle schema check, 0s stationary skew, Leg-0 teleport, and init/cache guards."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.yml").write_text((REPO_ROOT / "config.yml").read_text(encoding="utf-8"), encoding="utf-8")

            # F-22a: cairn init quotes/backslashes in --title & invalid --start-date rejection + clean-cache root guard
            bad_d_c, _, bad_d_e = run_cli_quiet([
                "init", "2026-08_bad-date", "--config", str(root / "config.yml"), "--start-date", "2026-02-31",
            ])
            self.assertEqual(bad_d_c, 2)
            self.assertIn("YYYY-MM-DD", bad_d_e)

            photos = root / "photos"
            t_base = datetime(2026, 8, 10, 8, 0, tzinfo=timezone.utc)
            # Stationary/POST photos at hike endpoint (37.76, -107.64) + a supersonic Leg-0 jump on 2026-08-11
            for idx in range(4):
                make_geotagged_jpg(
                    photos / f"P_{idx + 1}.jpg",
                    f"2026:08:10 09:{10 + idx * 5:02d}:00",
                    37.7600,
                    -107.6400,
                    tz_offset="+00:00",
                )
            make_geotagged_jpg(photos / "T_1.jpg", "2026:08:11 08:00:00", 37.0000, -107.0000, tz_offset="+00:00")
            make_geotagged_jpg(photos / "T_2.jpg", "2026:08:11 08:01:00", 39.0000, -107.0000, tz_offset="+00:00")
            make_geotagged_jpg(photos / "T_3.jpg", "2026:08:11 08:25:00", 39.0040, -107.0000, tz_offset="+00:00")

            in_c, _, in_e = run_cli_quiet([
                "init", "2026-08_quote-guard",
                "--config", str(root / "config.yml"),
                "--title", 'Rim "North" \\ Loop',
                "--timezone", "UTC",
                "--source-folder", str(photos),
            ])
            self.assertEqual(in_c, 0, in_e)
            q_cfg = load_config(root / "config.yml", trip="2026-08_quote-guard", require_trip=True)
            self.assertEqual(q_cfg.excel_upload.drive_sheet_title, 'Rim "North" \\ Loop GPX Tracks')

            trip_dir = root / "trips" / "2026-08_quote-guard"
            write_synthetic_gpx(
                trip_dir / "gpx" / "2026-08-10.gpx",
                t_base,
                [(37.7500, -107.6500, 2500.0), (37.7600, -107.6400, 2550.0)],
                step_minutes=30.0,
            )

            # F-22b: Stationary POST-track photos have 0s skew (not -600s)
            chk_c, chk_out, chk_e = run_cli_quiet(["check", "--config", str(root / "config.yml"), "--day", "2026-08-10"])
            self.assertEqual(chk_c, 0, chk_e)
            self.assertIn("0s (aligned)", chk_out)

            # F-22c: Leg-0 teleport jump on 2026-08-11 splits into 2 <trkseg> blocks & breadcrumb ORS ele receives api_key
            (trip_dir / "trip.yml").write_text(
                'trip:\n  timezone: "UTC"\nphoto_gpx:\n  mode: "breadcrumb"\n  elevation_source: "ors"\n',
                encoding="utf-8",
            )
            seen_keys: list[str | None] = []

            def spy_enrich(pts: list, _cfg: object, api_key: str | None, **_kw: object) -> str:
                """Capture resolved ORS API key forwarded during breadcrumb synthesis."""
                seen_keys.append(api_key)
                for pt in pts:
                    pt.ele_m = 2100.0
                return "ors"

            with patch("cairn_log.pipeline.synthesize_gpx.enrich_track_elevations", side_effect=spy_enrich):
                sy_c, _, sy_e = run_cli_quiet([
                    "synth", "--config", str(root / "config.yml"), "--day", "2026-08-11", "--api-key", "test-ors-key",
                ])
            self.assertEqual(sy_c, 0, sy_e)
            self.assertEqual(seen_keys, ["test-ors-key"])
            synth_xml = (trip_dir / "gpx" / "synth-20260811-synthesized-route.gpx").read_text(encoding="utf-8")
            self.assertEqual(synth_xml.count("<trkseg>"), 2)

            # F-21a: Manual split + exclude_files re-run prunes excluded file on disk & updates synced item path
            run_cli_quiet(["units", "--config", str(root / "config.yml"), "--day", "2026-08-10"])
            d1_out = trip_dir / "output" / "2026-08-10"
            u1_d = d1_out / "Day01_01"
            u2_d = d1_out / "Day01_02"
            u2_d.mkdir()
            shutil.move(str(u1_d / "P_3.jpg"), str(u2_d / "P_3.jpg"))
            shutil.move(str(u1_d / "P_4.jpg"), str(u2_d / "P_4.jpg"))

            (trip_dir / "trip.yml").write_text(
                'trip:\n  timezone: "UTC"\nmedia:\n  exclude_files:\n    - "P_2.jpg"\n',
                encoding="utf-8",
            )
            u_re_c, _, u_re_e = run_cli_quiet(["units", "--config", str(root / "config.yml"), "--day", "2026-08-10"])
            self.assertEqual(u_re_c, 0, u_re_e)
            self.assertEqual(sorted(p.name for p in u1_d.iterdir()), ["P_1.jpg"])
            self.assertEqual(sorted(p.name for p in u2_d.iterdir()), ["P_3.jpg", "P_4.jpg"])
            self.assertNotIn("P_2.jpg", (d1_out / "_review" / "manifest.md").read_text(encoding="utf-8"))

            cfg_sync = load_config(root / "config.yml", trip="2026-08_quote-guard", require_trip=True)
            plans, _ = build_trip_plan(cfg_sync)
            synced_dp, _, _ = sync_day_plan_with_output(plans[0], [], cfg_sync)
            self.assertEqual(synced_dp["units"][0]["items"][0]["path"].resolve(), (u1_d / "P_1.jpg").resolve())

            # Verify --force removes 3-digit Day01_100 folders
            extra_u100 = d1_out / "Day01_100"
            extra_u100.mkdir()
            run_cli_quiet(["units", "--config", str(root / "config.yml"), "--day", "2026-08-10", "--force"])
            self.assertFalse(extra_u100.exists())

            # F-21b: cairn unbundle rejects mismatched unit frontmatter before writing any files
            bad_bundle = root / "bad_bundle.md"
            bad_bundle.write_text(
                "<!-- BEGIN FILE: Day01_01_description.md -->\n"
                "---\nunit: Day99_99\ntitle: Wrong Unit\n---\n\n## Story\nMismatch.\n"
                "<!-- END FILE: Day01_01_description.md -->\n",
                encoding="utf-8",
            )
            ub_bad_c, _, ub_bad_e = run_cli_quiet([
                "unbundle", "--config", str(root / "config.yml"), "--source", str(bad_bundle),
            ])
            self.assertEqual(ub_bad_c, 2)
            self.assertIn("Day99_99", ub_bad_e)
            self.assertFalse((trip_dir / "descriptions" / "Day01_01_description.md").exists())

            # F-22d: cairn clean-cache refuses to rmtree misconfigured workspace/root directories
            (trip_dir / "trip.yml").write_text('trip:\n  timezone: "UTC"\nmaps:\n  tile_cache_dir: "."\n', encoding="utf-8")
            cc_bad_c, _, cc_bad_e = run_cli_quiet(["clean-cache", "--config", str(root / "config.yml"), "--trip", trip_dir.name, "--all"])
            self.assertEqual(cc_bad_c, 2)
            self.assertIn("unsafe non-cache directory", cc_bad_e)
            self.assertTrue((root / "config.yml").is_file())


if __name__ == "__main__":
    unittest.main()
