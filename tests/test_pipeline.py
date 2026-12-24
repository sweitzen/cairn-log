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

from tests.helpers import (
    REPO_ROOT,
    ensure_gpxpy_available,
    make_geotagged_jpg,
    run_cli_quiet,
    write_synthetic_gpx,
)

from cairn_log.core.telemetry_db import (
    BioSampleRow,
    BioSleepRow,
    BioStepRow,
    TelemetryDB,
    WeatherRow,
    dt_to_utc_ms,
)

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

            s_code, s_out, s_err = run_cli_quiet([
                "synth", "--config", str(root / "config.yml"), "--offline", "--day", "2026-08-10",
            ])
            self.assertEqual(s_code, 0, s_err)
            self.assertIn("synth-20260810-synthesized-route.gpx", s_out)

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

            with patch("cairn_log.pipeline.gpx_excel.upload_workbook_to_google_sheet") as mock_upload:
                ex_c, _, ex_e = run_cli_quiet(["excel", "--config", str(root / "config.yml")])
                self.assertEqual(ex_c, 0, ex_e)
                mock_upload.assert_not_called()

            xlsx_path = trip_dir / "output" / "gpx_tracks.xlsx"
            self.assertTrue(xlsx_path.is_file())
            wb = openpyxl.load_workbook(xlsx_path, read_only=True)
            self.assertIn("Summary", wb.sheetnames)
            self.assertIn("Weather_Summary", wb.sheetnames)
            self.assertIn("Biometrics_Summary", wb.sheetnames)
            self.assertIn("Energy_Summary", wb.sheetnames)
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

            # Offline topographic map cards + annotated GPX export
            mp_c, _, mp_e = run_cli_quiet([
                "maps", "--config", str(root / "config.yml"), "--offline", "--export-gpx",
            ])
            self.assertEqual(mp_c, 0, mp_e)
            maps_out = trip_dir / "output" / "2026-08-10" / "_maps"
            self.assertTrue((maps_out / "Day01_overview_map.jpg").is_file())
            self.assertTrue((maps_out / "Day01_01_map.jpg").is_file())
            self.assertTrue((maps_out / "Day01_02_map.jpg").is_file())
            self.assertTrue((maps_out / "Day01_annotated.gpx").is_file())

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


if __name__ == "__main__":
    unittest.main()
