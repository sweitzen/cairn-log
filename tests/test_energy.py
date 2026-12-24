"""
cairn-log :: Looney LCDA Metabolic Engine, 25h DST Parity & Scenario Sweep Tests
================================================================================

Verifies:
  1. Looney LCDA walking metabolic equation physics (level, uphill, downhill,
     terrain factor, carried load ratio) and Keytel heart-rate expenditure
  2. Piecewise-linear ``PackStateTimeline`` mass conservation (food consumption,
     packaging retention, water refills/remaining anchors, pack events)
  3. 25-hour DST fall-back Sunday (``2026-11-01`` in ``America/Denver``) hourly
     binning parity across ``weather``, ``biometrics``, and ``energy`` with zero
     folded-hour collisions
  4. Durable ``trips/<slug>/energy/resolved_energy.yml`` archival snapshot,
     locked NAS isolation against conflicting workstation ``shared/*.yml``, and
     active workspace responsiveness to ``shared/*.yml`` edits
  5. ``cairn energy scenario`` (including per-day ``terrain_factor`` overrides)
     and ``cairn energy sweep`` across ``pack_delta_lb``, ``pack_weight_lb``,
     ``water_carry_l``, and ``intake_scale`` with non-zero sensitivity slopes
  6. Multi-source ``bio_sleep`` and ``bio_activities`` priority deduplication,
     vehicle shuttle exclusion in ``trail_hours`` / Keytel HR, and ``trip_plan`` /
     ``journal_model`` day selector & disk-sync invariants
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import shutil
import tempfile
import unittest

from tests.helpers import (
    REPO_ROOT,
    ensure_gpxpy_available,
    make_geotagged_jpg,
    run_cli_quiet,
    write_synthetic_gpx,
)

from cairn_log.config import load_config, save_trip_lock
from cairn_log.core.biometrics import analyze_trip_biometrics
from cairn_log.core.energy import (
    analyze_trip_energy,
    keytel_hr_kcal_per_min,
    looney_lcda_w_per_kg,
)
from cairn_log.core.energy_scenarios import run_parameter_sweep, run_scenario_comparison
from cairn_log.core.journal_model import compile_journal_trip_data
from cairn_log.core.pack_state import AthleteProfile
from cairn_log.core.telemetry_db import TelemetryDB
from cairn_log.core.trip_plan import (
    build_trip_plan,
    select_date_strings,
    sync_day_plan_with_output,
)
from cairn_log.core.weather import analyze_trip_weather
from cairn_log.domain.telemetry_models import (
    BioActivityRow,
    BioSampleRow,
    BioSleepRow,
    BioStepRow,
    WeatherRow,
    dt_to_utc_ms,
)

ensure_gpxpy_available()


class TestEnergyEngineAndDstParity(unittest.TestCase):
    """Physics, pack-mass conservation, 25-hour DST hourly join, and scenario sweep tests."""

    def test_looney_lcda_and_keytel_physics_monotonicity(self) -> None:
        """Verify Looney LCDA W/kg increases with grade, load ratio, and terrain factor."""
        athlete = AthleteProfile(body_weight_lb=170.0, height_in=70.0, age=35, sex="male")
        self.assertGreater(athlete.bmr_kcal_day, 1500.0)
        m_rest = athlete.m_rest_w_per_kg

        w_flat = looney_lcda_w_per_kg(1.25, 0.0, 0.20, 1.0, m_rest)
        w_climb = looney_lcda_w_per_kg(1.25, 12.0, 0.20, 1.0, m_rest)
        w_heavy = looney_lcda_w_per_kg(1.25, 12.0, 0.35, 1.0, m_rest)
        w_sand = looney_lcda_w_per_kg(1.25, 0.0, 0.20, 1.8, m_rest)
        w_gentle_down = looney_lcda_w_per_kg(1.25, -6.0, 0.20, 1.0, m_rest)

        self.assertGreater(w_climb, w_flat)
        self.assertGreater(w_heavy, w_climb)
        self.assertGreater(w_sand, w_flat)
        self.assertLess(w_gentle_down, w_climb)
        self.assertGreaterEqual(looney_lcda_w_per_kg(0.0, 0.0, 0.2, 1.0, m_rest), m_rest)

        hr_low = keytel_hr_kcal_per_min(110.0, athlete)
        hr_high = keytel_hr_kcal_per_min(155.0, athlete)
        self.assertGreater(hr_high, hr_low)

    def test_energy_pack_timeline_scenarios_sweep_and_standalone_snapshot(self) -> None:
        """Verify pack decay, non-zero sweeps, active vs locked snapshot isolation, and scenario CLI."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.yml").write_text((REPO_ROOT / "config.yml").read_text(encoding="utf-8"), encoding="utf-8")
            shared = root / "shared"
            shared.mkdir()
            (shared / "athlete_profile.yml").write_text(
                "body_weight_lb: 170.0\nheight_in: 70.0\nage: 35\nsex: \"male\"\n",
                encoding="utf-8",
            )
            (shared / "food_catalog.yml").write_text(
                "items:\n"
                "  trail_meal_pouch:\n"
                "    label: \"Trail Meal Pouch\"\n"
                "    kcal: 700\n"
                "    gross_g: 170\n"
                "    net_g: 150\n"
                "    carbs_g: 85\n"
                "    fat_g: 24\n"
                "    protein_g: 28\n"
                "  energy_bar:\n"
                "    label: \"Oat Energy Bar\"\n"
                "    kcal: 250\n"
                "    gross_g: 70\n"
                "    net_g: 66\n"
                "    carbs_g: 40\n"
                "    fat_g: 7\n"
                "    protein_g: 9\n",
                encoding="utf-8",
            )

            trip_dir = root / "trips" / "2026-08_energy-loop"
            (trip_dir / "gpx").mkdir(parents=True)
            (trip_dir / "trip.yml").write_text('trip:\n  timezone: "America/Denver"\n', encoding="utf-8")

            t0 = datetime(2026, 8, 10, 14, 0, tzinfo=timezone.utc)  # 08:00 MDT
            write_synthetic_gpx(
                trip_dir / "gpx" / "onx-20260810-valley-to-pass.gpx",
                t0,
                [(37.750 + i * 0.002, -107.650 + i * 0.002, 2600.0 + i * 45.0) for i in range(9)],
                step_minutes=20.0,
            )

            (trip_dir / "fuel_log.yml").write_text(
                "pack:\n"
                "  base_weight_lb: 18.0\n"
                "  food_container_lb: 0.2\n"
                "  initial_water_l: 2.0\n"
                "days:\n"
                "  \"2026-08-10\":\n"
                "    terrain_factor: 1.25\n"
                "    intake:\n"
                "      - label: \"Town Breakfast\"\n"
                "        phase: \"pre_hike\"\n"
                "        carried: false\n"
                "        kcal: 400\n"
                "      - item: \"energy_bar\"\n"
                "        qty: 2.0\n"
                "        phase: \"trail\"\n"
                "        time: \"10:00\"\n"
                "      - item: \"trail_meal_pouch\"\n"
                "        qty: 1.0\n"
                "        phase: \"camp\"\n"
                "        time: \"18:30\"\n"
                "    water:\n"
                "      - time: \"09:30\"\n"
                "        location: \"Mid Climb\"\n"
                "        remaining_l: 1.2\n"
                "      - time: \"11:00\"\n"
                "        location: \"Pass Spring\"\n"
                "        refill_to_l: 2.5\n"
                "scenarios:\n"
                "  ultralight:\n"
                "    label: \"12 lb Ultralight Base\"\n"
                "    pack_weight_lb: 12.0\n",
                encoding="utf-8",
            )

            code, out, err = run_cli_quiet(["energy", "--config", str(root / "config.yml")])
            self.assertEqual(code, 0, err)
            self.assertIn("resolved_energy.yml", out)

            durable_snap = trip_dir / "energy" / "resolved_energy.yml"
            self.assertTrue(durable_snap.is_file())
            self.assertFalse((trip_dir / "output" / "_resolved_energy.yml").exists())

            cfg_active = load_config(root / "config.yml", require_trip=True)

            # Verify pack_delta_lb sweep has baseline 0.0 and strictly positive TDEE sensitivity slope
            sw_delta = run_parameter_sweep(cfg_active, "pack_delta_lb=-6:6:6")
            self.assertEqual(sw_delta.baseline_value, 0.0)
            self.assertGreater(sw_delta.avg_kcal_per_unit, 0.0)
            self.assertGreater(sw_delta.points[-1].tdee_kcal, sw_delta.points[0].tdee_kcal)

            # Verify CLI aliases pack_weight_lb, water_carry_l, and intake_scale all sweep cleanly
            sw_pw = run_parameter_sweep(cfg_active, "pack_weight_lb=12:24:6")
            self.assertEqual(sw_pw.baseline_value, 18.0)
            self.assertGreater(sw_pw.avg_kcal_per_unit, 0.0)

            sw_water = run_parameter_sweep(cfg_active, "water_carry_l=1:3:1")
            self.assertEqual(sw_water.baseline_value, 2.0)
            self.assertGreater(sw_water.avg_kcal_per_unit, 0.0)

            sw_intake = run_parameter_sweep(cfg_active, "intake_scale=0.5:1.5:0.5")
            self.assertEqual(sw_intake.baseline_value, 1.0)
            self.assertAlmostEqual(sw_intake.points[0].intake_kcal * 3.0, sw_intake.points[2].intake_kcal, places=1)

            # Verify ad-hoc terrain_factor scenario overrides per-day terrain_factor in fuel_log.yml
            tf_results = run_scenario_comparison(cfg_active, adhoc_overlay={"terrain_factor": 1.65})
            self.assertEqual(len(tf_results), 2)
            self.assertGreater(tf_results[1].delta_trail_active_kcal, 20.0)

            sw_code, _, sw_err = run_cli_quiet([
                "energy", "--config", str(root / "config.yml"),
                "sweep", "--param", "pack_delta_lb=-6:6:6",
            ])
            self.assertEqual(sw_code, 0, sw_err)
            self.assertTrue((trip_dir / "output" / "_energy_sweep_pack_delta_lb.md").is_file())

            # Active unarchived workspace: editing shared/athlete_profile.yml updates TDEE immediately
            rep_170 = analyze_trip_energy(cfg_active)
            self.assertIsNotNone(rep_170)
            (shared / "athlete_profile.yml").write_text(
                "body_weight_lb: 195.0\nheight_in: 70.0\nage: 35\nsex: \"male\"\n",
                encoding="utf-8",
            )
            rep_195 = analyze_trip_energy(cfg_active)
            self.assertIsNotNone(rep_195)
            if rep_170 and rep_195:
                self.assertGreater(rep_195.total_tdee_kcal, rep_170.total_tdee_kcal)

            # Restore 170 lb, snapshot energy + trip.lock.yml, then mutate shared/*.yml to conflicting values:
            # locked archive must remain isolated from host shared/*.yml even while fuel_log.yml is present!
            (shared / "athlete_profile.yml").write_text(
                "body_weight_lb: 170.0\nheight_in: 70.0\nage: 35\nsex: \"male\"\n",
                encoding="utf-8",
            )
            run_cli_quiet(["energy", "--config", str(root / "config.yml")])
            save_trip_lock(cfg_active, "archive")

            (shared / "athlete_profile.yml").write_text(
                "body_weight_lb: 230.0\nheight_in: 74.0\nage: 28\nsex: \"male\"\n",
                encoding="utf-8",
            )
            (shared / "food_catalog.yml").write_text("items: {}\n", encoding="utf-8")

            rep_locked = analyze_trip_energy(cfg_active)
            self.assertIsNotNone(rep_locked)
            if rep_170 and rep_locked:
                self.assertAlmostEqual(rep_locked.total_tdee_kcal, rep_170.total_tdee_kcal, places=2)
                self.assertAlmostEqual(rep_locked.total_intake_kcal, 1600.0, places=2)

            # Delete shared/*.yml and fuel_log.yml completely: standalone snapshot still reproduces TDEE & sweeps
            shutil.rmtree(shared)
            (trip_dir / "fuel_log.yml").unlink()
            rep_standalone = analyze_trip_energy(cfg_active)
            self.assertIsNotNone(rep_standalone)
            if rep_170 and rep_standalone:
                self.assertAlmostEqual(rep_standalone.total_tdee_kcal, rep_170.total_tdee_kcal, places=2)
            sw_standalone = run_parameter_sweep(cfg_active, "pack_delta_lb=-5:5:5")
            self.assertGreater(sw_standalone.avg_kcal_per_unit, 0.0)

    def test_25_hour_dst_fallback_sunday_hourly_parity_across_all_engines(self) -> None:
        """Verify 2026-11-01 DST fall-back Sunday yields 25 distinct UTC hour bins in weather, bio, and energy."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.yml").write_text((REPO_ROOT / "config.yml").read_text(encoding="utf-8"), encoding="utf-8")
            shared = root / "shared"
            shared.mkdir()
            (shared / "athlete_profile.yml").write_text(
                "body_weight_lb: 170.0\nheight_in: 70.0\nage: 35\nsex: \"male\"\n",
                encoding="utf-8",
            )
            trip_dir = root / "trips" / "2026-11_dst-fallback"
            (trip_dir / "gpx").mkdir(parents=True)
            (trip_dir / "trip.yml").write_text('trip:\n  timezone: "America/Denver"\n', encoding="utf-8")
            (trip_dir / "fuel_log.yml").write_text("pack:\n  base_weight_lb: 16.0\ndays: {}\n", encoding="utf-8")

            day_start_utc = datetime(2026, 11, 1, 6, 0, tzinfo=timezone.utc)
            hike_start_utc = datetime(2026, 11, 1, 15, 0, tzinfo=timezone.utc)
            write_synthetic_gpx(
                trip_dir / "gpx" / "onx-20261101-canyon-rim.gpx",
                hike_start_utc,
                [(36.200 + i * 0.0015, -112.100 + i * 0.0015, 2100.0 - i * 15.0) for i in range(6)],
                step_minutes=20.0,
            )

            with TelemetryDB(shared / "telemetry.sqlite", create=True) as db:
                wx_rows: list[WeatherRow] = []
                step_rows: list[BioStepRow] = []
                hr_rows: list[BioSampleRow] = []
                for h_idx in range(25):
                    h_ms = dt_to_utc_ms(day_start_utc) + h_idx * 3_600_000
                    wx_rows.append(WeatherRow("a", h_ms + 60_000, 45.0 + h_idx * 0.5, 40.0))
                    step_rows.append(BioStepRow(h_ms, h_ms + 3_600_000, "garmin_watch", 100 + h_idx * 10))
                    hr_rows.append(BioSampleRow(h_ms + 120_000, "garmin_watch", "hr_bpm", 62.0 + h_idx))
                db.upsert_weather_samples(wx_rows)
                db.upsert_bio_steps(step_rows)
                db.upsert_bio_samples(hr_rows)

            cfg = load_config(root / "config.yml", require_trip=True)
            wx_rep = analyze_trip_weather(cfg)
            bio_rep = analyze_trip_biometrics(cfg)
            en_rep = analyze_trip_energy(cfg, bio_report=bio_rep)

            self.assertIsNotNone(wx_rep)
            self.assertIsNotNone(bio_rep)
            self.assertIsNotNone(en_rep)
            if wx_rep and bio_rep and en_rep:
                self.assertEqual(len(wx_rep.hourly_rows), 25)
                self.assertEqual(len(bio_rep.hourly_rows), 25)
                self.assertEqual(len(en_rep.hourly_rows), 25)
                self.assertEqual(len({r.hour_start_ms for r in wx_rep.hourly_rows}), 25)
                self.assertEqual(len({r.hour_start_ms for r in bio_rep.hourly_rows}), 25)
                self.assertEqual(len({r.hour_start_ms for r in en_rep.hourly_rows}), 25)
                expected_steps = sum(100 + i * 10 for i in range(25))
                self.assertEqual(bio_rep.total_trip_steps, expected_steps)

    def test_multisource_sleep_activity_dedup_vehicle_exclusion_and_day_selectors(self) -> None:
        """Verify sleep/activity source deduplication, vehicle exclusion in trail_hours/HR, and day_args filtering."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy2(REPO_ROOT / "config.yml", root / "config.yml")
            shared = root / "shared"
            shared.mkdir()
            (shared / "athlete_profile.yml").write_text(
                "body_weight_lb: 170.0\nheight_in: 70.0\nage: 35\nsex: \"male\"\n",
                encoding="utf-8",
            )

            photos = root / "photos"
            make_geotagged_jpg(photos / "D1_01.jpg", "2026:08:10 08:10:00", 37.7505, -107.6500, tz_offset="-06:00")
            make_geotagged_jpg(photos / "D1_02.jpg", "2026:08:10 08:25:00", 37.7520, -107.6500, tz_offset="-06:00")
            make_geotagged_jpg(photos / "D2_01.jpg", "2026:08:11 08:15:00", 37.7600, -107.6400, tz_offset="-06:00")

            trip_dir = root / "trips" / "2026-08_dedup-test"
            (trip_dir / "gpx").mkdir(parents=True)
            (trip_dir / "trip.yml").write_text('trip:\n  timezone: "America/Denver"\n', encoding="utf-8")
            (trip_dir / "sources.yml").write_text(f'directories:\n  - "{photos.as_posix()}"\n', encoding="utf-8")
            (trip_dir / "fuel_log.yml").write_text("pack:\n  base_weight_lb: 16.0\ndays: {}\n", encoding="utf-8")

            # Day 1 GPX: 40 min hiking (08:00..08:40 MDT) + 20 min 35 mph highway shuttle (08:40..09:00 MDT)
            t0 = datetime(2026, 8, 10, 14, 0, tzinfo=timezone.utc)
            write_synthetic_gpx(
                trip_dir / "gpx" / "garmin-20260810-hike-and-shuttle.gpx",
                t0,
                [
                    (37.7500, -107.6500, 2500.0),
                    (37.7515, -107.6500, 2530.0),
                    (37.7530, -107.6500, 2560.0),
                    (37.9200, -107.6500, 2400.0),  # ~11.7 mi in 20 min (~35 mph shuttle)
                ],
                creator="Garmin Connect",
                step_minutes=20.0,
            )
            t_d2 = datetime(2026, 8, 11, 14, 0, tzinfo=timezone.utc)
            write_synthetic_gpx(
                trip_dir / "gpx" / "garmin-20260811-day2.gpx",
                t_d2,
                [(37.7600, -107.6400, 2600.0), (37.7620, -107.6380, 2640.0)],
                creator="Garmin Connect",
                step_minutes=20.0,
            )

            t0_ms = dt_to_utc_ms(t0)
            sleep_s = dt_to_utc_ms(datetime(2026, 8, 10, 6, 0, tzinfo=timezone.utc))  # 00:00 MDT
            with TelemetryDB(shared / "telemetry.sqlite", create=True) as db:
                # Overlapping 6h sleep from garmin_watch (deep/rem) AND health_connect (light)
                db.upsert_bio_sleep([
                    BioSleepRow(sleep_s, sleep_s + 2 * 3_600_000, "garmin_watch", "deep"),
                    BioSleepRow(sleep_s + 2 * 3_600_000, sleep_s + 6 * 3_600_000, "garmin_watch", "rem"),
                    BioSleepRow(sleep_s, sleep_s + 6 * 3_600_000, "health_connect", "light"),
                ])
                # Overlapping hike session from garmin_watch (500 kcal) AND health_connect (480 kcal)
                db.upsert_bio_activities([
                    BioActivityRow("g_1", "garmin_watch", t0_ms, t0_ms + 2_400_000, sport="hiking", active_kcal=500),
                    BioActivityRow("hc_1", "health_connect", t0_ms + 60_000, t0_ms + 2_340_000, sport="hiking", active_kcal=480),
                ])
                # Steps only during 08:00..08:40 hike; 0 steps during 08:40..09:00 shuttle
                db.upsert_bio_steps([BioStepRow(t0_ms, t0_ms + 2_400_000, "garmin_watch", 4200)])
                # 6 HR samples during 40m hike (140 bpm) + 3 HR samples during 20m shuttle (70 bpm)
                hr_rows = [BioSampleRow(t0_ms + i * 360_000, "garmin_watch", "hr_bpm", 140.0) for i in range(6)]
                hr_rows.extend(
                    BioSampleRow(t0_ms + 2_520_000 + j * 300_000, "garmin_watch", "hr_bpm", 70.0) for j in range(3)
                )
                db.upsert_bio_samples(hr_rows)

            cfg = load_config(root / "config.yml", require_trip=True)
            bio_rep = analyze_trip_biometrics(cfg)
            self.assertIsNotNone(bio_rep)
            if bio_rep is not None:
                # 6 hours = 360 min (single-counted, not 720 min!) and 500 kcal (not 980 kcal!)
                self.assertAlmostEqual(bio_rep.days[0].sleep_total_min, 360.0, places=1)
                self.assertAlmostEqual(bio_rep.days[0].sleep_deep_min, 120.0, places=1)
                self.assertEqual(bio_rep.days[0].garmin_active_kcal, 500.0)

            en_rep = analyze_trip_energy(cfg, bio_report=bio_rep)
            self.assertIsNotNone(en_rep)
            if en_rep is not None:
                # 40 min hiking = 0.67 hr (excludes the 20 min vehicle shuttle!)
                self.assertAlmostEqual(en_rep.days[0].vehicle_min, 20.0, places=1)
                self.assertAlmostEqual(en_rep.days[0].trail_hours, round(40.0 / 60.0, 2), places=2)
                self.assertIsNotNone(en_rep.days[0].hr_active_kcal)

            # Verify compile_journal_trip_data honors day_args=["1"] by default (run_all=False)
            payload_d1, _ = compile_journal_trip_data(cfg, day_args=["1"])
            self.assertEqual(len(payload_d1["days"]), 1)
            self.assertEqual(payload_d1["days"][0]["date"], "2026-08-10")

            # Contradictory --day + --all raises ValueError
            with self.assertRaises(ValueError):
                select_date_strings(["2026-08-10", "2026-08-11"], ["1"], True, cfg)

            # Verify sync_day_plan_with_output refreshes items count and split_source="disk" after culling
            plans, _ = build_trip_plan(cfg)
            u_out = trip_dir / "output" / "2026-08-10" / "Day01_01"
            u_out.mkdir(parents=True)
            shutil.copy2(photos / "D1_01.jpg", u_out / "D1_01.jpg")
            synced_dp, found_disk, changed = sync_day_plan_with_output(plans[0], [], cfg)
            self.assertTrue(found_disk)
            self.assertTrue(changed)
            self.assertEqual(len(synced_dp["items"]), 1)
            self.assertEqual(synced_dp["split_source"], "disk")


if __name__ == "__main__":
    unittest.main()
