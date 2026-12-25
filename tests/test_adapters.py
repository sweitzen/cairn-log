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
import ast, os, struct, subprocess, sys, tempfile, unittest, zipfile
from unittest.mock import patch
from zoneinfo import ZoneInfo

from tests.helpers import REPO_ROOT, ensure_gpxpy_available, run_cli_quiet, write_synthetic_gpx

from cairn_log.adapters.garmin_fit import parse_garmin_fit_messages
from cairn_log.adapters.google_fit import normalize_google_fit_source, parse_google_fit_takeout_zip
from cairn_log.adapters.google_timeline import load_google_timeline
from cairn_log.adapters.govee import parse_govee_csv_file
from cairn_log.adapters.libreview import parse_libreview_csv
from cairn_log.config import load_config
from cairn_log.core.descriptions import unbundle_descriptions_text
from cairn_log.core.field_notes import load_field_notes
from cairn_log.core.gpx_io import classify_gpx_source_tag, ensure_kinematic_points, interpolate_gpx, load_gpx_dir_resolved, pretty_route_title
from cairn_log.core.media_io import extract_media_item
from cairn_log.core.route_synth import export_garmin_track_to_gpx
from cairn_log.core.telemetry_db import TelemetryDB, read_telemetry_db_stats
from cairn_log.core.telemetry_slices import load_biometrics_slices_dir, write_biometrics_slices_dir
from cairn_log.core.tz_history import extract_timeline_tz_windows
from cairn_log.domain.telemetry_models import BioActivityRecordRow, BioActivityRow, BioStepRow, WeatherRow, dt_to_utc_ms
from cairn_log.domain.time_windows import TravelTzWindow
from cairn_log.services.dem import bilinear_sample_dem_m
from cairn_log.services.exiftool import verify_exiftool_readback
from cairn_log.services.ors_routing import PhotoStop, TrackPointRec, classify_leg_profile, enrich_track_elevations, route_stops_ors
from cairn_log.services.tiles import fetch_basemap_image, resolve_basemap_preset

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

    def test_garmin_fit_sessionless_fk_multisession_and_typed_midnight_steps(self) -> None:
        """Verify sessionless FIT parent row synthesis, multi-session matching, and per-type/midnight steps."""
        t0 = datetime(2026, 8, 10, 23, 45, tzinfo=timezone.utc)
        sessionless_msgs = {
            "device_info_mesgs": [{"manufacturer": "garmin", "garmin_product": "watch_pro"}],
            "record_mesgs": [
                {"timestamp": t0, "heart_rate": 122},
                {"timestamp": t0 + timedelta(minutes=5), "heart_rate": 134},
            ],
            "monitoring_mesgs": [
                {"timestamp": t0, "activity_type": "walking", "steps": 8000},
                {"timestamp": t0, "activity_type": "running", "steps": 400},
                {"timestamp": t0, "activity_type": "all", "steps": 8400},
                # 15 min later: walking +250, running +100
                {"timestamp": t0 + timedelta(minutes=15), "activity_type": "walking", "steps": 8250},
                {"timestamp": t0 + timedelta(minutes=15), "activity_type": "running", "steps": 500},
                {"timestamp": t0 + timedelta(minutes=15), "activity_type": "all", "steps": 8750},
                # Post-midnight counter reset: walking resets to 120, running resets to 0
                {"timestamp": t0 + timedelta(minutes=30), "activity_type": "walking", "steps": 120},
                {"timestamp": t0 + timedelta(minutes=30), "activity_type": "running", "steps": 0},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parsed = parse_garmin_fit_messages(sessionless_msgs, source_path=root / "sessionless.fit")
            self.assertEqual(parsed.devices[0].model, "watch_pro")
            self.assertEqual(len(parsed.activities), 1)
            self.assertEqual(parsed.activities[0].avg_hr, 128)
            self.assertEqual(len(parsed.steps), 2)
            self.assertEqual(parsed.steps[0].steps, 350)
            self.assertEqual(parsed.steps[1].steps, 120)

            # Verify FK constraint passes when inserting sessionless records into TelemetryDB
            db_path = root / "telemetry.sqlite"
            with TelemetryDB(db_path, create=True) as db:
                db.upsert_bio_activities(parsed.activities)
                db.upsert_bio_activity_records(parsed.activity_records)

            # Multi-session record routing
            multi_msgs = {
                "session_mesgs": [
                    {"start_time": t0, "timestamp": t0 + timedelta(minutes=20), "sport": "hiking"},
                    {
                        "start_time": t0 + timedelta(minutes=60),
                        "timestamp": t0 + timedelta(minutes=90),
                        "sport": "running",
                    },
                ],
                "record_mesgs": [
                    {"timestamp": t0 + timedelta(minutes=10), "heart_rate": 118},
                    {"timestamp": t0 + timedelta(minutes=75), "heart_rate": 162},
                ],
            }
            multi_res = parse_garmin_fit_messages(multi_msgs, source_path=root / "multisess.fit")
            self.assertEqual(len(multi_res.activities), 2)
            self.assertEqual(multi_res.activity_records[0].activity_id, multi_res.activities[0].activity_id)
            self.assertEqual(multi_res.activity_records[1].activity_id, multi_res.activities[1].activity_id)

    def test_db_rollback_19col_activity_slices_and_takeout_waypoint_interpolation(self) -> None:
        """Verify TelemetryDB rollback on error, 19-col activity slice fidelity, and Takeout waypoint timestamps."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "telemetry.sqlite"
            t0_ms = dt_to_utc_ms(datetime(2026, 8, 10, 12, 0, tzinfo=timezone.utc))
            with TelemetryDB(db_path, create=True) as db:
                db.upsert_weather_samples([WeatherRow("a", t0_ms, 60.0, 40.0)])

            with self.assertRaises(ValueError):
                with TelemetryDB(db_path, create=True) as db:
                    db.upsert_weather_samples([WeatherRow("a", t0_ms + 60_000, 99.9, 10.0)])
                    raise ValueError("simulated mid-transaction error")

            with TelemetryDB(db_path, create=False) as ro_db:
                rows = ro_db.query_weather_samples()
                self.assertEqual(len(rows), 1)
                self.assertEqual(ro_db.get_ingested_sha256s(), set())

            # Full 19-field BioActivityRow slice round-trip + stale CSV cleanup
            bdir = root / "biometrics"
            full_act = BioActivityRow(
                activity_id="fit_full_1",
                source="garmin_watch",
                start_ms=t0_ms,
                end_ms=t0_ms + 3_600_000,
                sport="hiking",
                sub_sport="trail",
                pack_weight_kg=12.5,
                distance_m=5420.5,
                ascent_m=410.2,
                descent_m=125.4,
                active_kcal=645,
                avg_hr=139,
                max_hr=171,
                avg_cadence_spm=112.4,
                avg_power_w=218.5,
                aerobic_te=3.6,
                anaerobic_te=1.2,
                training_load=142.0,
                gpx_exported="garmin-20260810-hiking.gpx",
            )
            write_biometrics_slices_dir(
                bdir,
                [BioStepRow(t0_ms, t0_ms + 60_000, "garmin_watch", 95)],
                [],
                [],
                [full_act],
            )
            loaded = load_biometrics_slices_dir(bdir)
            self.assertIsNotNone(loaded)
            if loaded is not None:
                self.assertEqual(loaded[3][0], full_act)
            # Re-writing with empty steps removes stale biometrics_steps.csv
            write_biometrics_slices_dir(bdir, [], [], [], [full_act])
            self.assertFalse((bdir / "biometrics_steps.csv").exists())

            # Takeout waypointPath timestamp interpolation across (s_u, e_u)
            tl_takeout = root / "takeout_semantic.json"
            tl_takeout.write_text(
                json.dumps({
                    "timelineObjects": [{
                        "activitySegment": {
                            "duration": {
                                "startTimestamp": "2026-08-10T14:00:00Z",
                                "endTimestamp": "2026-08-10T15:00:00Z",
                            },
                            "activityType": "HIKING",
                            "waypointPath": {
                                "waypoints": [
                                    {"latE7": 377500000, "lngE7": -1076500000},
                                    {"latE7": 377550000, "lngE7": -1076450000},
                                ]
                            },
                        }
                    }]
                }),
                encoding="utf-8",
            )
            tl_res = load_google_timeline(tl_takeout)
            pts = tl_res.days_by_date["2026-08-10"].points
            self.assertEqual(len(pts), 2)
            self.assertGreater(pts[0].ts, datetime(2026, 8, 10, 14, 0, tzinfo=timezone.utc).timestamp())
            self.assertGreater(pts[1].ts, pts[0].ts)
            self.assertLess(pts[1].ts, datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc).timestamp())

    def test_services_media_streaming_field_notes_unbundle_and_synth_gpx_tags(self) -> None:
        """Verify basemap aliases/offline_grid, Subject readback, tail-moov MP4, inline [private], and synth GPX tags."""
        import numpy as np

        # 1. Basemap aliases & offline_grid preset
        self.assertEqual(resolve_basemap_preset("opentopo").name, "opentopomap")
        self.assertEqual(resolve_basemap_preset("Esri.Hybrid").name, "esri_hybrid")
        offline_preset = resolve_basemap_preset("offline_grid")
        self.assertEqual(offline_preset.name, "offline_grid")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            img, had_tiles = fetch_basemap_image(offline_preset, (-1e7, -9.9e6, 4e6, 4.1e6), 160, 120, root / "tiles")
            self.assertFalse(had_tiles)
            self.assertEqual(img.size, (160, 120))

            # 2. bilinear_sample_dem_m returns meters from a feet DEM grid
            dem_ft = np.full((4, 4), 3280.839895, dtype=np.float64)
            ele_m = bilinear_sample_dem_m(dem_ft, (-1.25e7, -1.24e7, 4.3e6, 4.4e6), 36.4, -111.8)
            self.assertIsNotNone(ele_m)
            if ele_m is not None:
                self.assertAlmostEqual(ele_m, 1000.0, places=1)

            # 3. ExifTool Subject/tag readback verification (scalar and list JSON forms)
            target_jpg = root / "tagged.jpg"
            target_jpg.write_bytes(b"JPG")
            recs = [{
                "SourceFile": target_jpg.as_posix(),
                "XMP-dc:Description": "Rim light",
                "XMP-dc:Title": "Unit 1",
                "XMP-dc:Subject": ["alpine", "ridge"],
            }]
            bad_proc_out = json.dumps([{
                "SourceFile": target_jpg.as_posix(),
                "Description": "Rim light",
                "Title": "Unit 1",
                "Subject": "alpine",
            }])
            with patch("cairn_log.services.exiftool.subprocess.run") as mock_run:
                mock_run.return_value.returncode = 0
                mock_run.return_value.stdout = bad_proc_out
                errs = verify_exiftool_readback(Path("/usr/bin/exiftool"), recs)
                self.assertEqual(len(errs), 1)
                self.assertIn("Subject/tag mismatch", errs[0])

            # 4. Streaming QuickTime tail-moov extraction past a > 2.5 MiB mdat box
            cfg = load_config(REPO_ROOT / "config.yml", require_trip=False)
            mp4_path = root / "tail_moov_clip.mp4"
            qt_ctime = int(datetime(2026, 8, 10, 16, 30, 0, tzinfo=timezone.utc).timestamp()) + 2_082_844_800
            ftyp = struct.pack(">I4s4sI4s", 20, b"ftyp", b"isom", 0, b"isom")
            mdat_payload_len = 2_600_000
            mdat_hdr = struct.pack(">I4sQ", 1, b"mdat", 16 + mdat_payload_len)
            mvhd_body = struct.pack(">BBBBII", 0, 0, 0, 0, qt_ctime, qt_ctime) + b"\x00" * 16
            mvhd_box = struct.pack(">I4s", 8 + len(mvhd_body), b"mvhd") + mvhd_body
            moov_box = struct.pack(">I4s", 8 + len(mvhd_box), b"moov") + mvhd_box
            with mp4_path.open("wb") as vf:
                vf.write(ftyp)
                vf.write(mdat_hdr)
                vf.seek(len(ftyp) + 16 + mdat_payload_len)
                vf.write(moov_box)
            v_item = extract_media_item(mp4_path, "clips", cfg)
            self.assertIsNotNone(v_item)
            if v_item is not None:
                self.assertEqual(v_item["time_source"], "QuickTime")
                self.assertEqual(v_item["time_utc"], datetime(2026, 8, 10, 16, 30, 0, tzinfo=timezone.utc))

            # 5. Inline [private] and leading HH:MM field_notes parsing
            fn_md = root / "field_notes.md"
            fn_md.write_text(
                "## 2026-08-10\n"
                "- 08:20 Big horn sheep on bench\n"
                "- 08:25 [private] Personal blister check\n"
                "- Cache coordinates near spring [secret]\n",
                encoding="utf-8",
            )
            book = load_field_notes(fn_md)
            day_notes = book.by_date["2026-08-10"]
            self.assertEqual(len(day_notes), 3)
            self.assertEqual(day_notes[0].time_hhmm, "08:20")
            self.assertFalse(day_notes[0].is_private)
            self.assertEqual(day_notes[1].time_hhmm, "08:25")
            self.assertTrue(day_notes[1].is_private)
            self.assertNotIn("[private]", day_notes[1].text.lower())
            self.assertTrue(day_notes[2].is_private)

            # 6. Direct path-traversal rejection in unbundle_descriptions_text
            with self.assertRaises(ValueError):
                unbundle_descriptions_text("<!-- BEGIN FILE: ../escape.md -->\nx\n<!-- END FILE: ../escape.md -->")

            # 7. classify_gpx_source_tag without gpx_obj on synth-*.gpx + ensure_kinematic_points
            synth_bc = root / "synth-20260810-synthesized-route.gpx"
            synth_bc.write_text(
                '<?xml version="1.0"?><gpx version="1.1" creator="cairn-log GPX Synthesizer (photo breadcrumb)"/>',
                encoding="utf-8",
            )
            synth_rt = root / "synth-20260811-synthesized-route.gpx"
            synth_rt.write_text(
                '<?xml version="1.0"?><gpx version="1.1" creator="cairn-log GPX Synthesizer (ORS + USGS 3DEP)"/>',
                encoding="utf-8",
            )
            self.assertEqual(classify_gpx_source_tag(synth_bc), "photo_breadcrumb")
            self.assertEqual(classify_gpx_source_tag(synth_rt), "photo_routed")
            self.assertEqual(pretty_route_title("synth-20260810-canyon-rim.gpx"), "Canyon Rim")

            kin = ensure_kinematic_points(
                [
                    {"lat": 36.0, "lon": -112.0, "ele_ft": 5000.0, "ts": 1000.0},
                    {"lat": 36.001, "lon": -112.0, "ele_ft": 5020.0, "ts": 1060.0},
                ],
                cfg,
            )
            self.assertGreater(kin[1]["step_dist_m"], 100.0)
            self.assertAlmostEqual(kin[0]["smooth_ele_ft"], 5010.0, places=1)

    def test_lazy_services_openpyxl_isolation_and_config_free_ors_routing(self) -> None:
        """Verify lazy services/openpyxl isolation, config-free ors_routing, and gpxpy layer boundaries."""
        for rel_p in ("src/cairn_log/adapters/garmin_fit.py", "src/cairn_log/pipeline/synthesize_gpx.py"):
            tree = ast.parse((REPO_ROOT / rel_p).read_text(encoding="utf-8"))
            gpx_imps = [
                n for n in ast.walk(tree)
                if (isinstance(n, ast.Import) and any(a.name.startswith("gpxpy") for a in n.names))
                or (isinstance(n, ast.ImportFrom) and (n.module or "").startswith("gpxpy"))
            ]
            self.assertEqual(gpx_imps, [], f"Unexpected gpxpy import in {rel_p}")
        ors_tree = ast.parse((REPO_ROOT / "src/cairn_log/services/ors_routing.py").read_text(encoding="utf-8"))
        cfg_imps = [
            n for n in ast.walk(ors_tree)
            if isinstance(n, ast.ImportFrom) and (n.module or "").startswith("cairn_log.config")
        ]
        self.assertEqual(cfg_imps, [])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(REPO_ROOT / "src"))
            iso_code = (
                "import sys; "
                "sys.modules['openpyxl'] = None; "
                "import cairn_log.cli; "
                "sys.modules['PIL'] = None; sys.modules['PIL.Image'] = None; "
                "import cairn_log.core.energy_scenarios, cairn_log.services, "
                "cairn_log.services.exiftool, cairn_log.services.gnis; "
                "assert hasattr(cairn_log.services, 'resolve_exiftool_binary'); "
                "print('ISOLATED_OK')"
            )
            proc = subprocess.run(
                [sys.executable, "-B", "-c", iso_code],
                cwd=root, env=env, capture_output=True, text=True, timeout=15, check=True,
            )
            self.assertEqual(proc.stdout.strip(), "ISOLATED_OK")

            t0 = datetime(2026, 8, 10, 14, 0, tzinfo=timezone.utc)
            s_a = PhotoStop(36.100, -112.100, t0, t0, ele_exif_m=1800.0)
            s_b = PhotoStop(36.110, -112.100, t0 + timedelta(minutes=30), t0 + timedelta(minutes=30), ele_exif_m=2000.0)
            prof, _, _ = classify_leg_profile(s_a, s_b, profile="hike")
            self.assertEqual(prof, "foot-hiking")
            legs = route_stops_ors([s_a, s_b], cache_dir=root / "ors_cache", offline=True)
            self.assertEqual((len(legs), legs[0].routed), (1, False))
            pts = [
                TrackPointRec(36.100, -112.100, 1800.0, t0),
                TrackPointRec(36.105, -112.100, None, t0 + timedelta(minutes=15)),
                TrackPointRec(36.110, -112.100, 2000.0, t0 + timedelta(minutes=30)),
            ]
            src_lbl = enrich_track_elevations(
                pts, offline=True, elevation_source="exif",
                dem_cache_dir=root / "dem_cache", ors_cache_dir=root / "ors_cache",
            )
            self.assertEqual(src_lbl, "exif")
            self.assertAlmostEqual(pts[1].ele_m or 0.0, 1900.0, places=1)


if __name__ == "__main__":
    unittest.main()
