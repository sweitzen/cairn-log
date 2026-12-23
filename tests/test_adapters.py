"""
cairn-log :: Vendor Adapters, SQLite Telemetry & GPX Resolution Tests
=====================================================================

Exercises ``TelemetryDB`` schema/CRUD invariants, multi-source GPX priority and
gap splicing, Google Timeline JSON parsing, Garmin ``.FIT`` ingestion/export,
LibreView CGM 2-track DP de-interleaving, and ``Timeline.json`` travel timezone
inference with boundary snapping.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from tests._helpers import REPO_ROOT, _ensure_gpxpy_available, _make_geotagged_jpg

_ensure_gpxpy_available()


class TestTelemetryAndAdapters(unittest.TestCase):
    """Unit and integration tests for SQLite persistence, GPX resolution, and vendor adapters."""

    def test_bio_activities_upsert_preserves_child_records(self) -> None:
        """Verify re-upserting a ``bio_activities`` header updates in place without cascading child deletes."""
        from cairn_log.core.telemetry_db import (
            BioActivityRecordRow,
            BioActivityRow,
            DeviceRecord,
            TelemetryDB,
        )

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "telemetry.sqlite"
            with TelemetryDB(db_path, create=True) as db:
                db.register_device(DeviceRecord("garmin_fenix9", "Fenix 9", "biometrics", "garmin"))
                db.upsert_bio_activities([
                    BioActivityRow(
                        activity_id="act_001",
                        source="garmin_fenix9",
                        start_ms=1_795_300_000_000,
                        end_ms=1_795_303_600_000,
                        sport="hiking",
                        active_kcal=420.0,
                        gpx_exported="fenix-20261122-hike.gpx",
                    )
                ])
                db.upsert_bio_activity_records([
                    BioActivityRecordRow("act_001", 1_795_300_000_000, hr_bpm=128, cadence_spm=104),
                    BioActivityRecordRow("act_001", 1_795_300_060_000, hr_bpm=134, cadence_spm=108),
                ])

                db.upsert_bio_activities([
                    BioActivityRow(
                        activity_id="act_001",
                        source="garmin_fenix9",
                        start_ms=1_795_300_000_000,
                        end_ms=1_795_303_600_000,
                        sport="hiking",
                        active_kcal=455.0,
                        gpx_exported=None,
                    )
                ])

                conn = db._require_conn()
                recs = conn.execute(
                    "SELECT ts_ms, hr_bpm FROM bio_activity_records WHERE activity_id = ? ORDER BY ts_ms",
                    ("act_001",),
                ).fetchall()
                acts = conn.execute(
                    "SELECT active_kcal, gpx_exported FROM bio_activities WHERE activity_id = ?",
                    ("act_001",),
                ).fetchall()
                self.assertEqual(len(recs), 2)
                self.assertEqual(len(acts), 1)
                self.assertEqual(acts[0][0], 455.0)
                self.assertEqual(acts[0][1], "fenix-20261122-hike.gpx")

    def test_google_timeline_pure_adapter_load(self) -> None:
        """Verify ``adapters.google_timeline.load_google_timeline`` parses Android JSON without ``CairnConfig``."""
        from datetime import timedelta
        from cairn_log.adapters.google_timeline import load_google_timeline

        mst = timezone(timedelta(hours=-7))
        with tempfile.TemporaryDirectory() as tmp:
            tl_path = Path(tmp) / "Timeline.json"
            tl_path.write_text(
                json.dumps({
                    "semanticSegments": [
                        {
                            "startTime": "2026-11-21T10:00:00.000-07:00",
                            "endTime": "2026-11-21T10:30:00.000-07:00",
                            "timelinePath": [
                                {"point": "32.0063°, -109.3579°", "time": "2026-11-21T10:05:00.000-07:00"},
                                {"point": "32.0080°, -109.3550°", "time": "2026-11-21T10:20:00.000-07:00"},
                            ],
                        },
                        {
                            "startTime": "2026-11-21T10:30:00.000-07:00",
                            "endTime": "2026-11-21T11:00:00.000-07:00",
                            "activity": {
                                "topCandidate": {"type": "HIKING", "probability": 0.95},
                                "start": {"latLng": "32.0080°, -109.3550°"},
                                "end": {"latLng": "32.0110°, -109.3500°"},
                            },
                        },
                    ]
                }),
                encoding="utf-8",
            )
            res = load_google_timeline(tl_path, local_tz=mst, target_dates={"2026-11-21"})
            self.assertEqual(res.formats_detected, ("android_timeline",))
            self.assertIn("2026-11-21", res.days_by_date)
            day = res.days_by_date["2026-11-21"]
            self.assertGreaterEqual(len(day.points), 2)
            self.assertEqual(len(day.activities), 1)
            self.assertEqual(day.activities[0].mapped_profile, "foot-hiking")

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

    def test_gpx_multi_source_priority_and_gap_splicing(self) -> None:
        """Verify GPX source priority (garmin_fenix > onx > breadcrumb), gap splicing, and provenance across CLI stages."""
        import gpxpy.gpx as mod_gpx
        from datetime import timedelta
        from openpyxl import load_workbook
        from cairn_log.cli import main as cli_main
        from cairn_log.config import load_config
        from cairn_log.core.gpx_io import format_gpx_provenance, load_gpx_dir_resolved

        def _write_gpx(path: Path, creator: str, times_min: list[int], ele_offset_m: float = 0.0) -> None:
            """Write a synthetic GPX 1.1 track for priority/splicing verification."""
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
    unittest.main()
