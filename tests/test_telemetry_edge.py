"""
cairn-log :: Telemetry Adapter, Timezone & Ingestion Edge Tests
===============================================================

Verifies domain-level invariants across vendor telemetry parsers and SQLite ingestion:
  1. LibreView CGM 1-minute-shifted DST/travel duplicate-hour 2-track DP
     de-interleaving, intra-serial 3rd+ duplicate counting, and ``fold=1`` manual scans
  2. Govee newest-first (descending) CSV normalization, multi-chunk ZIP ``fold=1``
     continuity, travel timezone windows, ``NaN``/RH filtering, and SQLite URI escaping
  3. Non-overlapping Timeline travel timezone bounds, recursive directory ingestion,
     default ``shared/`` auto-discovery, and ``--delete-weather-device`` re-import
  4. Garmin FIT ``NaN``/``Inf`` & ``65535`` daily kcal sentinel filtering, ``[-90, 90]``
     latitude bounds, watch-local midnight step rollover vs. jitter, and per-session GPX
  5. Google Fit ``NaN`` ``fitValue`` resilience and ``"awake"`` / ``"out-of-bed"`` sleep exclusion
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile
from zoneinfo import ZoneInfo

from tests.helpers import REPO_ROOT, ensure_gpxpy_available, run_cli_quiet

from cairn_log.adapters.garmin_fit import export_garmin_track_to_gpx, parse_garmin_fit_messages
from cairn_log.adapters.google_fit import parse_google_fit_takeout_zip
from cairn_log.adapters.govee import parse_govee_csv_file, parse_govee_zip_file
from cairn_log.adapters.libreview import parse_libreview_csv
from cairn_log.config import load_config
from cairn_log.core.ingest import ingest_telemetry_sources
from cairn_log.core.telemetry_db import TelemetryDB
from cairn_log.core.tz_history import extract_timeline_tz_windows
from cairn_log.domain.telemetry_models import (
    BioSampleRow,
    BioSleepRow,
    WeatherRow,
    dt_to_utc_ms,
    resolve_sleep_by_priority,
    utc_ms_to_dt,
)

ensure_gpxpy_available()


class TestTelemetryEdgeAndInvariants(unittest.TestCase):
    """Regression and mathematical invariant tests for telemetry adapters and SQLite ingestion."""

    def test_libreview_1min_shifted_dst_deinterleave_dups_and_fold_scans(self) -> None:
        """Verify 1-min-shifted DST fall-back CGM de-interleaving, 3rd+ duplicate counting, and fold=1 scans."""
        denver = ZoneInfo("America/Denver")
        header = (
            "Glucose Data,Generated,2026-11-02\n"
            "Device,Serial Number,Device Timestamp,Record Type,"
            "Historic Glucose mg/dL,Scan Glucose mg/dL,Strip Glucose mg/dL\n"
        )
        seq_rows = [
            "Libre3,SN1,11-01-2026 12:46 AM,0,105,,",
            "Libre3,SN1,11-01-2026 01:01 AM,0,110,,",
            "Libre3,SN1,11-01-2026 01:16 AM,0,115,,",
            "Libre3,SN1,11-01-2026 01:31 AM,0,120,,",
            "Libre3,SN1,11-01-2026 01:46 AM,0,125,,",
            # Post-fallback fold=1 MST hour (1-minute offset from MDT pass) + manual scan at 01:18 AM
            "Libre3,SN1,11-01-2026 01:02 AM,0,180,,",
            "Libre3,SN1,11-01-2026 01:17 AM,0,185,,",
            "Libre3,SN1,11-01-2026 01:18 AM,1,,186,",
            "Libre3,SN1,11-01-2026 01:32 AM,0,190,,",
            "Libre3,SN1,11-01-2026 01:47 AM,0,195,,",
            "Libre3,SN1,11-01-2026 02:02 AM,0,200,,",
        ]
        interleaved_rows = [
            "Libre3,SN1,11-01-2026 12:46 AM,0,105,,",
            "Libre3,SN1,11-01-2026 01:01 AM,0,110,,",
            "Libre3,SN1,11-01-2026 01:02 AM,0,180,,",
            "Libre3,SN1,11-01-2026 01:16 AM,0,115,,",
            "Libre3,SN1,11-01-2026 01:16 AM,0,115,,",
            "Libre3,SN1,11-01-2026 01:16 AM,0,115,,",  # 3rd identical timestamp -> collapsed
            "Libre3,SN1,11-01-2026 01:17 AM,0,185,,",
            "Libre3,SN1,11-01-2026 01:18 AM,1,,186,",
            "Libre3,SN1,11-01-2026 01:31 AM,0,120,,",
            "Libre3,SN1,11-01-2026 01:32 AM,0,190,,",
            "Libre3,SN1,11-01-2026 01:46 AM,0,125,,",
            "Libre3,SN1,11-01-2026 01:47 AM,0,195,,",
            "Libre3,SN1,11-01-2026 02:02 AM,0,200,,",
        ]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p_seq = root / "seq_glucose_1.csv"
            p_seq.write_text(header + "\n".join(seq_rows) + "\n", encoding="utf-8")
            res_seq = parse_libreview_csv(p_seq, home_tz=denver)
            self.assertEqual(res_seq.deinterleaved_hours, 1)
            self.assertEqual(res_seq.historic_points, 10)
            self.assertEqual(res_seq.scan_points, 1)

            hist_seq = [
                (utc_ms_to_dt(s.ts_ms).strftime("%H:%MZ"), s.value)
                for s in res_seq.samples
                if s.metric == "glucose_mg_dl"
            ]
            self.assertEqual(
                hist_seq,
                [
                    ("06:46Z", 105.0),
                    ("07:01Z", 110.0),
                    ("07:16Z", 115.0),
                    ("07:31Z", 120.0),
                    ("07:46Z", 125.0),
                    ("08:02Z", 180.0),
                    ("08:17Z", 185.0),
                    ("08:32Z", 190.0),
                    ("08:47Z", 195.0),
                    ("09:02Z", 200.0),
                ],
            )
            scans_seq = [s for s in res_seq.samples if s.metric == "glucose_scan_mg_dl"]
            self.assertEqual(utc_ms_to_dt(scans_seq[0].ts_ms).strftime("%H:%MZ"), "08:18Z")

            # Pre-sorted interleaved CSV with an extra 3rd duplicate row at 01:16 AM
            p_int = root / "int_glucose_1.csv"
            p_int.write_text(header + "\n".join(interleaved_rows) + "\n", encoding="utf-8")
            res_int = parse_libreview_csv(p_int, home_tz=denver)
            self.assertGreaterEqual(res_int.deinterleaved_hours, 1)
            self.assertGreaterEqual(res_int.cross_device_duplicates_collapsed, 1)
            scans_int = [s for s in res_int.samples if s.metric == "glucose_scan_mg_dl"]
            self.assertEqual(utc_ms_to_dt(scans_int[0].ts_ms).strftime("%H:%MZ"), "08:18Z")

            # Normal summer day isolated 2-minute sensor restart must NOT shift timestamps by +1h
            p_norm = root / "norm_glucose_1.csv"
            p_norm.write_text(
                header
                + "Libre3,SN1,08-10-2026 02:00 PM,0,104,,\n"
                + "Libre3,SN1,08-10-2026 02:02 PM,0,106,,\n"
                + "Libre3,SN1,08-10-2026 02:17 PM,0,109,,\n",
                encoding="utf-8",
            )
            res_norm = parse_libreview_csv(p_norm, home_tz=denver)
            self.assertEqual(res_norm.deinterleaved_hours, 0)
            norm_utcs = [utc_ms_to_dt(s.ts_ms).strftime("%H:%MZ") for s in res_norm.samples]
            self.assertEqual(norm_utcs, ["20:00Z", "20:02Z", "20:17Z"])

    def test_govee_descending_dst_zip_continuity_nan_rh_and_sqlite_uri_escape(self) -> None:
        """Verify descending Govee CSVs, multi-ZIP DST fold continuity, NaN/RH filtering, and SQLite URI escaping."""
        denver = ZoneInfo("America/Denver")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Descending pre-fallback CSV must stay in fold=0 (07:15Z..07:45Z), never jumping to 08:xxZ
            p_desc_pre = root / "thermo_hygro_a.csv"
            p_desc_pre.write_text(
                "Timestamp,Temperature_Fahrenheit,Relative_Humidity\n"
                "2026-11-01 01:45:00,42.0,60.0\n"
                "2026-11-01 01:30:00,43.0,59.0\n"
                "2026-11-01 01:15:00,44.0,58.0\n"
                "2026-11-01 01:10:00,nan,55.0\n"
                "2026-11-01 01:05:00,45.0,250.0\n",
                encoding="utf-8",
            )
            res_pre = parse_govee_csv_file(p_desc_pre, export_tz=denver)
            self.assertEqual(
                [(utc_ms_to_dt(r.ts_ms).strftime("%H:%MZ"), r.temp_f) for r in res_pre.rows],
                [("07:15Z", 44.0), ("07:30Z", 43.0), ("07:45Z", 42.0)],
            )

            # 2. Multi-chunk ZIP splitting the 2026-11-01 DST fall-back transition across two CSV files
            z_dst = root / "thermo_hygro_b.zip"
            with zipfile.ZipFile(z_dst, "w") as zf:
                zf.writestr(
                    "chunk_part1.csv",
                    "Timestamp,Temperature_Fahrenheit,Relative_Humidity\n"
                    "2026-11-01 00:45:00,46.0,50.0\n"
                    "2026-11-01 01:45:00,44.0,52.0\n",
                )
                zf.writestr(
                    "chunk_part2.csv",
                    "Timestamp,Temperature_Fahrenheit,Relative_Humidity\n"
                    "2026-11-01 01:15:00,41.0,56.0\n"
                    "2026-11-01 02:15:00,39.0,58.0\n",
                )
            res_zip = parse_govee_zip_file(z_dst, export_tz=denver)
            self.assertEqual(
                [(utc_ms_to_dt(r.ts_ms).strftime("%H:%MZ"), r.temp_f) for r in res_zip.rows],
                [("06:45Z", 46.0), ("07:45Z", 44.0), ("08:15Z", 41.0), ("09:15Z", 39.0)],
            )

            # 3. TelemetryDB NaN float resilience & read-only URI escaping for '?', '#', and '%' in folder paths
            special_db = root / "folder?with#special%20chars" / "telemetry.sqlite"
            t_ms = dt_to_utc_ms(datetime(2026, 8, 10, 12, 0, tzinfo=timezone.utc))
            with TelemetryDB(special_db, create=True) as db:
                n_wx = db.upsert_weather_samples([
                    WeatherRow("a", t_ms, 62.5, 40.0),
                    WeatherRow("a", t_ms + 60_000, float("nan"), 40.0),
                ])
                n_bio = db.upsert_bio_samples([
                    BioSampleRow(t_ms, "garmin_watch", "hr_bpm", 128.0),
                    BioSampleRow(t_ms + 1000, "garmin_watch", "hr_bpm", float("inf")),
                ])
                self.assertEqual((n_wx, n_bio), (1, 1))

            with TelemetryDB(special_db, create=False) as ro_db:
                self.assertEqual(len(ro_db.query_weather_samples()), 1)
                self.assertEqual(len(ro_db.query_bio_samples()), 1)

    def test_travel_tz_nonoverlap_recursive_ingest_govee_tz_and_delete_reingest(self) -> None:
        """Verify non-overlapping travel TZ windows, recursive dir ingest, Govee TZ windows, and delete+re-ingest."""
        denver = ZoneInfo("America/Denver")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.yml").write_text((REPO_ROOT / "config.yml").read_text(encoding="utf-8"), encoding="utf-8")

            # 1. Westbound return flight (UTC-04:00 -> Denver UTC-06:00 at 15:00Z): post-landing 09:30 MDT must stay home
            tl_p = root / "Timeline.json"
            tl_p.write_text(
                json.dumps({
                    "semanticSegments": [
                        {
                            "startTime": "2026-08-10T12:00:00Z",
                            "endTime": "2026-08-12T15:00:00Z",
                            "startTimeTimezoneUtcOffsetMinutes": -240,
                            "endTimeTimezoneUtcOffsetMinutes": -240,
                        },
                        {
                            "startTime": "2026-08-12T15:00:00Z",
                            "endTime": "2026-08-12T18:00:00Z",
                            "startTimeTimezoneUtcOffsetMinutes": -360,
                            "endTimeTimezoneUtcOffsetMinutes": -360,
                        },
                    ]
                }),
                encoding="utf-8",
            )
            wins = extract_timeline_tz_windows(tl_p, denver)
            self.assertEqual(len(wins), 1)
            post_landing_naive = datetime(2026, 8, 12, 9, 30)
            self.assertFalse(wins[0].start_naive <= post_landing_naive <= wins[0].end_naive)

            # 2. Recursive directory ingest + Govee --tz-window localization + delete-weather-device re-ingest
            nested = root / "exports" / "2026" / "sensors"
            nested.mkdir(parents=True)
            hidden_dir = root / "exports" / ".hidden"
            hidden_dir.mkdir(parents=True)
            (hidden_dir / "thermo_hygro_a.csv").write_text(
                "Timestamp,Temperature_Fahrenheit,Relative_Humidity\n2026-08-10 08:00:00,99.0,99.0\n",
                encoding="utf-8",
            )
            csv_b = nested / "thermo_hygro_b.csv"
            csv_b.write_text(
                "Timestamp,Temperature_Fahrenheit,Relative_Humidity\n2026-08-10 09:00:00,58.0,45.0\n",
                encoding="utf-8",
            )

            c_ing, out_ing, err_ing = run_cli_quiet([
                "ingest", "--config", str(root / "config.yml"),
                "--tz-window", "2026-08-10..2026-08-10=America/Denver",
                str(root / "exports"),
            ])
            self.assertEqual(c_ing, 0, err_ing)
            self.assertIn("device=b", out_ing)

            with TelemetryDB(root / "shared" / "telemetry.sqlite", create=False) as ro_db:
                b_rows = ro_db.query_weather_samples(device_ids=["b"])
                self.assertEqual(len(b_rows), 1)
                # 09:00 America/Denver (MDT -06:00) == 15:00 UTC
                self.assertEqual(utc_ms_to_dt(b_rows[0].ts_ms).strftime("%H:%MZ"), "15:00Z")
                self.assertEqual(ro_db.query_weather_samples(device_ids=["a"]), [])

            # Delete device 'b' and re-ingest WITHOUT --force: must re-import rather than SKIP!
            c_del, _, _ = run_cli_quiet([
                "ingest", "--config", str(root / "config.yml"), "--delete-weather-device", "b",
            ])
            self.assertEqual(c_del, 0)
            c_re, out_re, _ = run_cli_quiet([
                "ingest", "--config", str(root / "config.yml"), str(csv_b),
            ])
            self.assertEqual(c_re, 0)
            self.assertNotIn("SKIP", out_re)
            self.assertIn("1 rows", out_re)

            # 3. `cairn ingest` with no positional paths auto-discovers configured files in shared/
            shared_csv = root / "shared" / "thermo_hygro_a.csv"
            shared_csv.write_text(
                "Timestamp,Temperature_Fahrenheit,Relative_Humidity\n2026-08-10 10:00:00,61.0,40.0\n",
                encoding="utf-8",
            )
            c_auto, out_auto, err_auto = run_cli_quiet(["ingest", "--config", str(root / "config.yml")])
            self.assertEqual(c_auto, 0, err_auto)
            self.assertIn("device=a", out_auto)

    def test_garmin_fit_sentinels_lat_bounds_midnight_steps_and_multisession_gpx(self) -> None:
        """Verify FIT NaN/Inf/65535 sentinels, lat bounds, watch-local midnight steps vs jitter, and per-session GPX."""
        denver = ZoneInfo("America/Denver")
        t_d1_22 = datetime(2026, 8, 10, 22, 0, tzinfo=timezone.utc)
        t_d2_0330 = datetime(2026, 8, 11, 3, 30, tzinfo=timezone.utc)
        t_d2_0340 = datetime(2026, 8, 11, 3, 40, tzinfo=timezone.utc)
        t_d2_0350 = datetime(2026, 8, 11, 3, 50, tzinfo=timezone.utc)

        messages = {
            "daily_summary_mesgs": [
                {"date_local": "2026-08-10", "active_kcal": 65535, "bmr_kcal": 65535, "resting_heart_rate": float("inf")},
                {"date_local": "2026-08-11", "active_kcal": 820, "bmr_kcal": 1740},
            ],
            "monitoring_mesgs": [
                {"timestamp": float("nan"), "steps": 100},
                {"timestamp": t_d1_22, "steps": 500},
                # Post-midnight morning steps (1200 > 500): must record full 1200, not 1200 - 500 = 700!
                {"timestamp": t_d2_0330, "steps": 1200},
                # Same-day downward counter jitter (1192 < 1200): must record 0 phantom steps!
                {"timestamp": t_d2_0340, "steps": 1192},
                # Recovery above high-water mark (1230 - 1200 = +30 steps)
                {"timestamp": t_d2_0350, "steps": 1230},
            ],
            "session_mesgs": [
                {"start_time": datetime(2026, 8, 10, 13, 0, tzinfo=timezone.utc), "timestamp": datetime(2026, 8, 10, 13, 30, tzinfo=timezone.utc), "sport": "training"},
                {"start_time": datetime(2026, 8, 10, 14, 0, tzinfo=timezone.utc), "timestamp": datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc), "sport": "hiking"},
                {"start_time": datetime(2026, 8, 10, 17, 0, tzinfo=timezone.utc), "timestamp": datetime(2026, 8, 10, 18, 0, tzinfo=timezone.utc), "sport": "cycling"},
            ],
            "record_mesgs": [
                {"timestamp": datetime(2026, 8, 10, 13, 10, tzinfo=timezone.utc), "heart_rate": 115, "lat": 125.0, "lon": -107.65},
                {"timestamp": datetime(2026, 8, 10, 14, 10, tzinfo=timezone.utc), "lat": 37.75, "lon": -107.65, "altitude": 2800.0},
                {"timestamp": datetime(2026, 8, 10, 14, 50, tzinfo=timezone.utc), "lat": 37.76, "lon": -107.64, "altitude": 2900.0},
                {"timestamp": datetime(2026, 8, 10, 17, 10, tzinfo=timezone.utc), "lat": 37.90, "lon": -107.50, "altitude": 2500.0},
                {"timestamp": datetime(2026, 8, 10, 17, 50, tzinfo=timezone.utc), "lat": 38.00, "lon": -107.40, "altitude": 2400.0},
            ],
        }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parsed = parse_garmin_fit_messages(messages, source_path=root / "multi.fit", local_tz=timezone.utc)
            self.assertIsNone(parsed.daily[0].active_kcal)
            self.assertIsNone(parsed.daily[0].bmr_kcal)
            self.assertEqual((parsed.daily[1].active_kcal, parsed.daily[1].bmr_kcal), (820, 1740))
            self.assertIsNone(parsed.activity_records[0].lat)
            self.assertEqual([s.steps for s in parsed.steps], [1200, 30])

            # Verify Colorado evening hike crossing 00:00 UTC (17:30 MDT -> 20:00 MDT) does NOT reset counter
            eve_parsed = parse_garmin_fit_messages(
                {
                    "monitoring_mesgs": [
                        {"timestamp": datetime(2026, 8, 10, 23, 30, tzinfo=timezone.utc), "steps": 15000},
                        {"timestamp": datetime(2026, 8, 11, 2, 0, tzinfo=timezone.utc), "steps": 17000},
                    ]
                },
                source_path=root / "eve.fit",
                local_tz=denver,
            )
            self.assertEqual([s.steps for s in eve_parsed.steps], [2000])

            # Multi-session GPX export writes 2 <trkseg> blocks named after the first GPS-bearing sport ('hiking')
            gpx_out = export_garmin_track_to_gpx(parsed, root / "gpx")
            self.assertIsNotNone(gpx_out)
            if gpx_out is not None:
                self.assertEqual(gpx_out.name, "garmin-20260810-hiking.gpx")
                self.assertEqual(gpx_out.read_text(encoding="utf-8").count("<trkseg>"), 2)

            # Verify ingest_telemetry_sources sets gpx_exported only on GPS-bearing sessions (not indoor session 0)
            (root / "config.yml").write_text((REPO_ROOT / "config.yml").read_text(encoding="utf-8"), encoding="utf-8")
            fit_file = root / "multi.fit"
            fit_file.write_bytes(b"\x0e\x10\x00\x00\x00\x00\x00\x00.FIT\x00\x00")
            cfg = load_config(root / "config.yml", require_trip=False)
            with patch("cairn_log.core.ingest.parse_garmin_fit_file", return_value=parsed):
                ingest_telemetry_sources(cfg, sources=[fit_file], export_gpx_dir=root / "gpx_ing")
            with TelemetryDB(root / "shared" / "telemetry.sqlite", create=False) as ro_db:
                acts = ro_db.query_bio_activities()
                self.assertIsNone(acts[0].gpx_exported)
                self.assertEqual(acts[1].gpx_exported, "garmin-20260810-hiking.gpx")
                self.assertEqual(acts[2].gpx_exported, "garmin-20260810-hiking.gpx")

    def test_google_fit_nan_values_and_awake_sleep_exclusion(self) -> None:
        """Verify Google Fit ignores NaN fitValue floats and omits 'awake'/'out-of-bed' sleep stages."""
        with tempfile.TemporaryDirectory() as tmp:
            zpath = Path(tmp) / "Takeout.zip"
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr(
                    "Takeout/Fit/All Data/derived_com.google.step_count.delta_com.google.json",
                    '{"Data Points": ['
                    '{"startTimeNanos": "1754800000000000000", "endTimeNanos": "1754800600000000000", "fitValue": [{"value": {"fpVal": NaN}}]},'
                    '{"startTimeNanos": "1754800600000000000", "endTimeNanos": "1754801200000000000", "fitValue": [{"value": {"intVal": 340}}]}'
                    ']}',
                )
                zf.writestr(
                    "Takeout/Fit/All Data/derived_com.google.sleep.segment_com.google.json",
                    json.dumps({
                        "Data Points": [
                            {"startTimeNanos": "1754800000000000000", "endTimeNanos": "1754801800000000000", "originDataSourceId": "healthconnect", "fitValue": [{"value": {"intVal": 1}}]},
                            {"startTimeNanos": "1754801800000000000", "endTimeNanos": "1754803600000000000", "originDataSourceId": "healthconnect", "fitValue": [{"value": {"intVal": 3}}]},
                            {"startTimeNanos": "1754803600000000000", "endTimeNanos": "1754807200000000000", "originDataSourceId": "healthconnect", "fitValue": [{"value": {"intVal": 5}}]},
                        ]
                    }),
                )
            res = parse_google_fit_takeout_zip(zpath)
            self.assertEqual([s.steps for s in res.steps], [340])
            self.assertEqual([(s.stage, s.end_ms - s.start_ms) for s in res.sleep], [("deep", 3_600_000)])

            # Priority dedup must never let an 'awake' row mask a lower-priority 'deep' sleep interval
            resolved_sl = resolve_sleep_by_priority(
                [
                    BioSleepRow(1000, 5000, "garmin_watch", "awake"),
                    BioSleepRow(1000, 5000, "health_connect", "deep"),
                ],
                ("garmin_watch", "health_connect"),
            )
            self.assertEqual([(s.source, s.stage) for s in resolved_sl], [("health_connect", "deep")])


if __name__ == "__main__":
    unittest.main()
