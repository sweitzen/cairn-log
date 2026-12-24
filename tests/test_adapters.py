"""
cairn-log :: Telemetry SQLite Store, Hardware/Cloud Adapters & GPX Splicing Tests
=================================================================================

Verifies:
  1. ``TelemetryDB`` Schema v1 read-only safety, ``bio_activities`` child record
     preservation on upsert, and arbitrary weather sensor device IDs
  2. Govee CSV/ZIP thermo-hygrometer ingestion, SHA-256 deduplication, and
     ``--delete-weather-device``
  3. Google Fit Takeout ZIP parsing and generic ``health_connect`` source
     normalization (without hardcoded personal phone model IDs)
  4. Garmin FIT pure message parsing (default ``garmin_watch`` source ID,
     sentinel sanitization, and ``garmin-YYYYMMDD-<sport>.gpx`` export)
  5. LibreView CGM CSV de-interleaving and travel timezone window alignment
     (including automatic extraction from Google Timeline JSON)
  6. Multi-source GPX priority selection, gap splicing, ``pretty_route_title``,
     and ``interpolate_gpx`` ``nearest_gap_sec`` completeness
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from zoneinfo import ZoneInfo
import zipfile

from tests.helpers import REPO_ROOT, ensure_gpxpy_available, run_cli_quiet, write_synthetic_gpx

from cairn_log.adapters.garmin_fit import export_garmin_track_to_gpx, parse_garmin_fit_messages
from cairn_log.adapters.google_fit import normalize_google_fit_source, parse_google_fit_takeout_zip
from cairn_log.adapters.google_timeline import load_google_timeline
from cairn_log.adapters.govee import parse_govee_csv_file
from cairn_log.adapters.libreview import parse_libreview_csv
from cairn_log.config import load_config
from cairn_log.core.gpx_io import (
    interpolate_gpx,
    load_gpx_dir_resolved,
    pretty_route_title,
)
from cairn_log.core.telemetry_db import (
    BioActivityRecordRow,
    BioActivityRow,
    TelemetryDB,
    WeatherRow,
    dt_to_utc_ms,
    read_telemetry_db_stats,
)
from cairn_log.core.tz_history import extract_timeline_tz_windows
from cairn_log.domain.time_windows import TravelTzWindow

ensure_gpxpy_available()


class TestTelemetryAndAdapters(unittest.TestCase):
    """Unit and integration tests for SQLite telemetry storage, adapters, and GPX splicing."""

    def test_telemetry_db_readonly_safety_arbitrary_devices_and_child_preservation(self) -> None:
        """Verify create=False never creates a file and bio_activities upserts keep child records."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "shared" / "telemetry.sqlite"
            stats_missing = read_telemetry_db_stats(db_path)
            self.assertFalse(stats_missing.exists)
            self.assertFalse(db_path.exists())

            with self.assertRaises(FileNotFoundError):
                with TelemetryDB(db_path, create=False):
                    pass
            self.assertFalse(db_path.exists())

            t0 = dt_to_utc_ms(datetime(2026, 8, 10, 12, 0, tzinfo=timezone.utc))
            with TelemetryDB(db_path, create=True) as db:
                db.upsert_weather_samples([
                    WeatherRow("sensor_alpha", t0, 62.4, 38.0),
                    WeatherRow("sensor_beta", t0, 61.9, 39.2),
                ])
                db.upsert_bio_activities([
                    BioActivityRow(
                        activity_id="act_001",
                        source="garmin_watch",
                        start_ms=t0,
                        end_ms=t0 + 3_600_000,
                        sport="hiking",
                        active_kcal=620,
                    )
                ])
                db.upsert_bio_activity_records([
                    BioActivityRecordRow(
                        activity_id="act_001",
                        ts_ms=t0 + 1000,
                        lat=37.2501,
                        lon=-107.6001,
                        ele_m=2450.0,
                        hr_bpm=134,
                    )
                ])
                # Re-upserting activity header must NOT cascade-delete child stream records
                db.upsert_bio_activities([
                    BioActivityRow(
                        activity_id="act_001",
                        source="garmin_watch",
                        start_ms=t0,
                        end_ms=t0 + 3_600_000,
                        sport="hiking",
                        active_kcal=635,
                    )
                ])

            with TelemetryDB(db_path, create=False) as ro_db:
                acts = ro_db.query_bio_activities()
                self.assertEqual(len(acts), 1)
                self.assertEqual(acts[0].active_kcal, 635)
                recs = ro_db.query_bio_activity_records("act_001")
                self.assertEqual(len(recs), 1)
                self.assertEqual(recs[0].hr_bpm, 134)

            stats = read_telemetry_db_stats(db_path)
            self.assertTrue(stats.exists)
            self.assertEqual(stats.weather_devices, ("sensor_alpha", "sensor_beta"))

    def test_govee_ingest_sha256_dedup_and_delete_weather_device(self) -> None:
        """Verify Govee CSV/ZIP ingestion into SQLite, SHA-256 skip, and --delete-weather-device."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.yml").write_text((REPO_ROOT / "config.yml").read_text(encoding="utf-8"), encoding="utf-8")

            csv_a = root / "thermo_hygro_alpha.csv"
            csv_a.write_text(
                "Timestamp for sample frequency every 1 min,Temperature_Fahrenheit,Relative_Humidity\n"
                "2026-08-10 08:00:00,54.2,48.5\n"
                "2026-08-10 08:01:00,54.5,48.0\n",
                encoding="utf-8",
            )
            parsed = parse_govee_csv_file(csv_a, device_id="alpha", export_tz=timezone.utc)
            self.assertEqual(parsed.device.device_id, "alpha")
            self.assertEqual(len(parsed.rows), 2)

            zip_b = root / "thermo_hygro_beta.zip"
            with zipfile.ZipFile(zip_b, "w") as zf:
                zf.writestr(
                    "beta_20260810.csv",
                    "Timestamp,Temperature_Fahrenheit,Relative_Humidity\n"
                    "2026-08-10 08:00:00,53.9,49.0\n",
                )

            code1, out1, err1 = run_cli_quiet([
                "ingest", "--config", str(root / "config.yml"), "--device", "alpha", str(csv_a),
            ])
            self.assertEqual(code1, 0, err1)
            self.assertIn("govee", out1)

            # Second ingest without --force skips identical SHA-256
            code2, out2, _ = run_cli_quiet([
                "ingest", "--config", str(root / "config.yml"), "--device", "alpha", str(csv_a),
            ])
            self.assertEqual(code2, 0)
            self.assertIn("SKIP", out2)

            code3, _, _ = run_cli_quiet([
                "ingest", "--config", str(root / "config.yml"), "--device", "beta", str(zip_b),
            ])
            self.assertEqual(code3, 0)

            stats = read_telemetry_db_stats(root / "shared" / "telemetry.sqlite")
            self.assertEqual(stats.weather_devices, ("alpha", "beta"))
            self.assertEqual(stats.weather_row_count, 3)

            code_del, out_del, _ = run_cli_quiet([
                "ingest", "--config", str(root / "config.yml"), "--delete-weather-device", "beta",
            ])
            self.assertEqual(code_del, 0)
            self.assertIn("Deleted 1 weather row(s)", out_del)
            stats_after = read_telemetry_db_stats(root / "shared" / "telemetry.sqlite")
            self.assertEqual(stats_after.weather_devices, ("alpha",))

    def test_google_fit_health_connect_generic_source_normalization(self) -> None:
        """Verify Health Connect phone streams normalize to generic 'health_connect' without hardware leaks."""
        src_id, label, vendor, model = normalize_google_fit_source(
            "raw:com.google.step_count.delta:com.google.android.apps.healthdata:healthconnect:AcmePhone:Model-Z9:abc123"
        )
        self.assertEqual(src_id, "health_connect")
        self.assertIn("Health Connect", label)
        self.assertEqual(vendor, "AcmePhone")
        self.assertEqual(model, "Model-Z9")

        with tempfile.TemporaryDirectory() as tmp:
            zpath = Path(tmp) / "takeout_fit.zip"
            t0_ns = int(datetime(2026, 8, 10, 14, 0, tzinfo=timezone.utc).timestamp() * 1_000_000_000)
            t1_ns = t0_ns + 300 * 1_000_000_000
            payload = {
                "Data Source": "derived:com.google.step_count.delta:com.google.android.apps.fitness:healthconnect:VendorX:Phone1",
                "Data Points": [
                    {
                        "startTimeNanos": t0_ns,
                        "endTimeNanos": t1_ns,
                        "originDataSourceId": "raw:com.google.step_count.delta:com.google.android.apps.healthdata:healthconnect:VendorX:Phone1",
                        "fitValue": [{"value": {"intVal": 512}}],
                    }
                ],
            }
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("Takeout/Fit/All Data/derived_com.google.step_count.delta_hc.json", json.dumps(payload))

            res = parse_google_fit_takeout_zip(zpath)
            self.assertEqual(len(res.steps), 1)
            self.assertEqual(res.steps[0].source, "health_connect")
            self.assertEqual(res.steps[0].steps, 512)

    def test_garmin_fit_message_parsing_default_source_and_gpx_export(self) -> None:
        """Verify Garmin FIT message parsing defaults to 'garmin_watch', clamps sentinels, and exports GPX."""
        t0 = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
        deg_to_sc = (2**31) / 180.0
        messages = {
            "device_info_mesgs": [{"manufacturer": "garmin", "garmin_product": "watch_pro"}],
            "session_mesgs": [{
                "start_time": t0,
                "timestamp": t0 + timedelta(minutes=30),
                "sport": "hiking",
                "sub_sport": "trail",
                "total_distance": 2400.0,
                "total_ascent": 180,
                "total_descent": 45,
                "total_calories": 390,
                "avg_heart_rate": 138,
                "max_heart_rate": 255,  # 0xFF invalid uint8 sentinel -> sanitized to None
            }],
            "record_mesgs": [
                {
                    "timestamp": t0 + timedelta(minutes=idx * 5),
                    "position_lat": int((37.7500 + idx * 0.001) * deg_to_sc),
                    "position_long": int((-107.6500 + idx * 0.001) * deg_to_sc),
                    "enhanced_altitude": 2800.0 + idx * 12.0,
                    "heart_rate": 132 + idx,
                    "cadence": 56,
                }
                for idx in range(5)
            ],
        }

        with tempfile.TemporaryDirectory() as tmp:
            fit_dummy = Path(tmp) / "20260810_morning_hike.fit"
            fit_dummy.write_bytes(b"FIT")
            parsed = parse_garmin_fit_messages(messages, source_path=fit_dummy)
            self.assertEqual(parsed.devices[0].device_id, "garmin_watch")
            self.assertEqual(len(parsed.activities), 1)
            self.assertIsNone(parsed.activities[0].max_hr)
            self.assertEqual(len(parsed.activity_records), 5)

            gpx_out_dir = Path(tmp) / "gpx"
            gpx_path = export_garmin_track_to_gpx(parsed, gpx_out_dir, local_tz=ZoneInfo("America/Denver"))
            self.assertIsNotNone(gpx_path)
            if gpx_path is not None:
                self.assertTrue(gpx_path.name.startswith("garmin-20260810-"))
                self.assertTrue(gpx_path.is_file())

    def test_libreview_cgm_deinterleave_and_timeline_timezone_windows(self) -> None:
        """Verify LibreView CGM CSV parsing and automatic travel timezone window extraction from Timeline."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tl_path = root / "Timeline.json"
            tl_payload = {
                "semanticSegments": [
                    {
                        "startTime": "2026-08-10T07:00:00.000-06:00",
                        "endTime": "2026-08-11T19:00:00.000-06:00",
                        "startTimeTimezoneUtcOffsetMinutes": -360,
                        "endTimeTimezoneUtcOffsetMinutes": -360,
                        "timelinePath": [
                            {"point": "37.7500°, -107.6500°", "time": "2026-08-10T09:00:00.000-06:00"},
                        ],
                    }
                ]
            }
            tl_path.write_text(json.dumps(tl_payload), encoding="utf-8")

            tl_loaded = load_google_timeline(tl_path, local_tz=ZoneInfo("America/Denver"))
            self.assertEqual(tl_loaded.total_points_kept, 1)

            auto_wins = extract_timeline_tz_windows(tl_path, ZoneInfo("UTC"))
            self.assertEqual(len(auto_wins), 1)

            cgm_csv = root / "patient_glucose_2026-08-15.csv"
            cgm_csv.write_text(
                "Glucose Data,Generated on,2026-08-15 12:00 UTC,Generated by,Test User\n"
                "Device,Serial Number,Device Timestamp,Record Type,Historic Glucose mg/dL,Scan Glucose mg/dL,Ketone mmol/L\n"
                "FreeStyle Libre 3,AAA-111,08-10-2026 09:00 AM,0,108,,\n"
                "FreeStyle Libre 3,AAA-111,08-10-2026 09:15 AM,0,114,,\n"
                "FreeStyle Libre 3,AAA-111,08-10-2026 09:20 AM,1,,118,\n",
                encoding="utf-8",
            )
            win = TravelTzWindow(
                start_naive=datetime(2026, 8, 10, 0, 0),
                end_naive=datetime(2026, 8, 12, 0, 0),
                tz=ZoneInfo("America/Denver"),
                tz_name="America/Denver",
            )
            cgm_res = parse_libreview_csv(cgm_csv, home_tz=timezone.utc, timezone_windows=[win])
            self.assertEqual(cgm_res.historic_points, 2)
            self.assertEqual(cgm_res.scan_points, 1)
            # 09:00 MDT (-06:00) == 15:00 UTC
            expected_ms = dt_to_utc_ms(datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc))
            hist_rows = [s for s in cgm_res.samples if s.metric == "glucose_mg_dl"]
            self.assertEqual(hist_rows[0].ts_ms, expected_ms)

    def test_gpx_priority_splicing_route_titles_and_interpolate_nearest_gap(self) -> None:
        """Verify garmin_watch > onx gap splicing, pretty_route_title, and interpolate_gpx nearest_gap_sec."""
        self.assertEqual(pretty_route_title("garmin-20260810-pass-th-to-basin-lake.gpx"), "Pass TH to Basin Lake")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.yml").write_text((REPO_ROOT / "config.yml").read_text(encoding="utf-8"), encoding="utf-8")
            trip_dir = root / "trips" / "2026-08_splice-test"
            gpx_dir = trip_dir / "gpx"
            gpx_dir.mkdir(parents=True)
            (trip_dir / "trip.yml").write_text('trip:\n  timezone: "UTC"\n', encoding="utf-8")

            t0 = datetime(2026, 8, 10, 14, 0, tzinfo=timezone.utc)
            # Primary garmin_watch track with a 30-minute dropout between t0+15m and t0+45m
            import gpxpy.gpx

            g_pri = gpxpy.gpx.GPX()
            g_pri.creator = "Garmin Connect"
            trk_p = gpxpy.gpx.GPXTrack(name="garmin-20260810-hiking")
            seg_p = gpxpy.gpx.GPXTrackSegment([
                gpxpy.gpx.GPXTrackPoint(37.750, -107.650, 2800.0, t0),
                gpxpy.gpx.GPXTrackPoint(37.752, -107.648, 2820.0, t0 + timedelta(minutes=15)),
                gpxpy.gpx.GPXTrackPoint(37.758, -107.642, 2890.0, t0 + timedelta(minutes=45)),
            ])
            trk_p.segments.append(seg_p)
            g_pri.tracks.append(trk_p)
            (gpx_dir / "garmin-20260810-hiking.gpx").write_text(g_pri.to_xml(), encoding="utf-8")

            # Backup onx track filling the dropout at t0+25m and t0+35m
            write_synthetic_gpx(
                gpx_dir / "onx-20260810-ridge-trail.gpx",
                t0,
                [
                    (37.750, -107.650, 2800.0),
                    (37.753, -107.647, 2835.0),
                    (37.755, -107.645, 2860.0),
                    (37.758, -107.642, 2890.0),
                ],
                step_minutes=15.0,
            )

            cfg = load_config(root / "config.yml", trip="2026-08_splice-test", require_trip=True)
            resolved = load_gpx_dir_resolved(gpx_dir, cfg)
            self.assertEqual(len(resolved), 1)
            day_gpx = resolved[0]
            self.assertEqual(day_gpx["gpx_source_tag"], "garmin_watch")
            self.assertEqual(day_gpx["spliced_sources"], ["onx"])

            # Verify interpolate_gpx always includes nearest_gap_sec across PRE, TRACK, and POST
            pre = interpolate_gpx(day_gpx, (t0 - timedelta(minutes=10)).timestamp())
            mid = interpolate_gpx(day_gpx, (t0 + timedelta(minutes=7)).timestamp())
            post = interpolate_gpx(day_gpx, (t0 + timedelta(minutes=90)).timestamp())
            self.assertEqual(pre["phase"], "PRE")
            self.assertIn("nearest_gap_sec", pre)
            self.assertEqual(mid["phase"], "TRACK")
            self.assertGreater(mid["nearest_gap_sec"], 0.0)
            self.assertEqual(post["phase"], "POST")
            self.assertIn("nearest_gap_sec", post)


if __name__ == "__main__":
    unittest.main()
