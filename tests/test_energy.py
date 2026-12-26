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

from datetime import timedelta
from zoneinfo import ZoneInfo

from cairn_log.config import load_config, save_trip_lock
from cairn_log.core.archive import archive_trip_workspace
from cairn_log.core.biometrics import analyze_trip_biometrics
from cairn_log.core.energy import (
    analyze_trip_energy,
    keytel_hr_kcal_per_min,
    looney_lcda_w_per_kg,
)
from cairn_log.core.energy_scenarios import apply_scenario_overlay, parse_sweep_spec, run_parameter_sweep, run_scenario_comparison
from cairn_log.core.day_selectors import select_date_strings
from cairn_log.core.gpx_alignment import load_optional_waypoints
from cairn_log.core.gpx_io import load_gpx_file, slice_gpx_points_for_unit
from cairn_log.core.journal_model import compile_journal_trip_data
from cairn_log.core.pack_state import AthleteProfile, PackStateTimeline, load_fuel_log_model
from cairn_log.core.telemetry_db import TelemetryDB
from cairn_log.core.telemetry_slices import load_biometrics_slices_dir
from cairn_log.core.trip_plan import build_trip_plan, sync_day_plan_with_output
from cairn_log.core.weather import analyze_trip_weather, calc_psychrometrics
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

    def test_closed_form_physics_overnight_water_pause_gaps_and_rearchive(self) -> None:
        """Verify closed-form BMR/Keytel/LCDA math, J-curve descent, overnight water stasis, 4h pauses, and re-archive."""
        ath_m = AthleteProfile(body_weight_lb=170.0, height_in=70.0, age=35, sex="male")
        ath_f = AthleteProfile(body_weight_lb=170.0, height_in=70.0, age=35, sex="female")
        w_kg = 170.0 * 0.45359237
        exp_bmr_m = 10.0 * w_kg + 6.25 * (70.0 * 2.54) - 5.0 * 35 + 5.0
        self.assertAlmostEqual(ath_m.bmr_kcal_day, exp_bmr_m, places=3)
        self.assertAlmostEqual(ath_f.bmr_kcal_day, exp_bmr_m - 166.0, places=3)
        exp_keytel = (-55.0969 + 0.6309 * 150.0 + 0.1988 * w_kg + 0.2017 * 35.0) / 4.184
        self.assertAlmostEqual(keytel_hr_kcal_per_min(150.0, ath_m), exp_keytel, places=4)

        m_rest = ath_m.m_rest_w_per_kg
        s_v, g_v, l_v, eta_v = 1.25, 10.0, 0.25, 1.2
        load_mult = 1.0 + 1.96 * (l_v ** 1.36)
        phi_g = 1.0 - (1.05 ** (1.0 - (1.1 ** (g_v + 32.0))))
        exp_lcda = m_rest + (0.28 + eta_v * (1.78 * (s_v ** 0.58) + 0.27 * (s_v ** 4.0) + 0.34 * s_v * g_v * phi_g)) * load_mult
        self.assertAlmostEqual(looney_lcda_w_per_kg(s_v, g_v, l_v, eta_v, m_rest), exp_lcda, places=5)

        # J-shaped downhill curve (-8% < 0% < -22% eccentric braking) and stationary jitter continuity (< 0.08 m/s)
        w_level = looney_lcda_w_per_kg(1.3, 0.0, 0.2, 1.2, m_rest)
        w_opt_down = looney_lcda_w_per_kg(1.3, -8.0, 0.2, 1.2, m_rest)
        w_steep_down = looney_lcda_w_per_kg(1.3, -22.0, 0.2, 1.2, m_rest)
        self.assertLess(w_opt_down, w_level)
        self.assertGreater(w_steep_down, w_opt_down)
        self.assertAlmostEqual(
            looney_lcda_w_per_kg(0.049, 0.0, 0.2, 1.2, m_rest),
            looney_lcda_w_per_kg(0.075, 0.0, 0.2, 1.2, m_rest),
            places=6,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy2(REPO_ROOT / "config.yml", root / "config.yml")
            shared = root / "shared"
            shared.mkdir()
            (shared / "athlete_profile.yml").write_text("body_weight_lb: 160.0\n", encoding="utf-8")
            (shared / "food_catalog.yml").write_text(
                "items:\n  dinner_pouch:\n    kcal: 600\n    gross_g: 150\n    net_g: 135\n    water_mix_ml: 350\n",
                encoding="utf-8",
            )
            trip_dir = root / "trips" / "2026-08_water-and-gap"
            (trip_dir / "gpx").mkdir(parents=True)
            (trip_dir / "trip.yml").write_text('trip:\n  timezone: "UTC"\n', encoding="utf-8")
            (trip_dir / "fuel_log.yml").write_text(
                "pack:\n  base_weight_lb: 15.0\n  initial_water_l: 3.0\n  rest_pack_off: \"false\"\n"
                "days:\n"
                "  \"2026-08-10\":\n"
                "    water:\n      - time: \"17:00\"\n        refill_to_l: 3.0\n        trash_drop: \"false\"\n"
                "    intake:\n"
                "      - label: \"Cafe\"\n        carried: \"false\"\n        kcal: 500\n        gross_g: 400\n"
                "      - item: \"dinner_pouch\"\n        phase: \"camp\"\n        time: \"18:30\"\n"
                "  \"2026-08-11\":\n"
                "    water:\n      - time: \"12:00\"\n        remaining_l: 1.0\n",
                encoding="utf-8",
            )
            d1_08 = datetime(2026, 8, 10, 8, 0, tzinfo=timezone.utc)
            d2_08 = datetime(2026, 8, 11, 8, 0, tzinfo=timezone.utc)
            # Day 1 has a 20-min hike (08:00..08:20) followed by a 4-hour paused-watch gap to 12:20 (and camp at 17:00)
            import gpxpy.gpx

            g1 = gpxpy.gpx.GPX()
            t1 = gpxpy.gpx.GPXTrack(name="day1")
            t1.segments.append(gpxpy.gpx.GPXTrackSegment([
                gpxpy.gpx.GPXTrackPoint(37.000, -107.0, 2500.0, d1_08),
                gpxpy.gpx.GPXTrackPoint(37.004, -107.0, 2520.0, d1_08 + timedelta(minutes=20)),
                gpxpy.gpx.GPXTrackPoint(37.035, -107.0, 2750.0, d1_08 + timedelta(hours=4, minutes=20)),
            ]))
            g1.tracks.append(t1)
            (trip_dir / "gpx" / "2026-08-10.gpx").write_text(g1.to_xml(), encoding="utf-8")
            write_synthetic_gpx(
                trip_dir / "gpx" / "2026-08-11.gpx",
                d2_08,
                [(37.035 + i * 0.002, -107.0, 2750.0 + i * 15.0) for i in range(13)],
                step_minutes=20.0,
            )

            with TelemetryDB(shared / "telemetry.sqlite", create=True) as db:
                # 1,000 off-GPX steps walked during the 4h paused-watch window (09:00..10:00Z)
                p_s = dt_to_utc_ms(d1_08 + timedelta(hours=1))
                db.upsert_bio_steps([BioStepRow(p_s, p_s + 3_600_000, "garmin_watch", 1000)])

            cfg = load_config(root / "config.yml", trip="2026-08_water-and-gap", require_trip=True)
            fm = load_fuel_log_model(cfg)
            self.assertIsNotNone(fm)
            if fm is not None:
                self.assertFalse(fm.rest_pack_off)
                self.assertFalse(fm.days["2026-08-10"].intake[0].carried)
                self.assertEqual(fm.days["2026-08-10"].intake[0].gross_g, 0.0)
                self.assertFalse(fm.days["2026-08-10"].water[0].trash_drop)

                trks_map = {
                    "2026-08-10": {"points": [{"ts": d1_08.timestamp()}, {"ts": (d1_08 + timedelta(hours=9)).timestamp()}]},
                    "2026-08-11": {"points": [{"ts": d2_08.timestamp()}, {"ts": (d2_08 + timedelta(hours=4)).timestamp()}]},
                }
                pst = PackStateTimeline(fm, trks_map, timezone.utc)
                # 3.0 L at 17:00 minus 0.35 L dinner mix at 18:30 = 2.65 L held flat all night until Day 2 08:00!
                self.assertAlmostEqual(pst.evaluate_at((d1_08 + timedelta(hours=14)).timestamp()).water_l, 2.65, places=3)
                self.assertAlmostEqual(pst.evaluate_at(d2_08.timestamp()).water_l, 2.65, places=3)
                self.assertAlmostEqual(pst.evaluate_at((d2_08 + timedelta(hours=2)).timestamp()).water_l, 1.825, places=3)
                self.assertAlmostEqual(pst.evaluate_at((d2_08 + timedelta(hours=4)).timestamp()).water_l, 1.0, places=3)

            en_rep = analyze_trip_energy(cfg)
            self.assertIsNotNone(en_rep)
            if en_rep is not None:
                # Day 1: only 20 min (0.33 hr) active trail; 4h pause gets resting BMR + 1000 * 0.045 = 45.0 camp kcal
                self.assertAlmostEqual(en_rep.days[0].trail_hours, 0.33, places=2)
                self.assertLess(en_rep.days[0].trail_active_kcal, 120.0)
                self.assertAlmostEqual(en_rep.days[0].camp_active_kcal, 45.0, places=1)
                self.assertAlmostEqual(en_rep.days[0].bmr_kcal, en_rep.athlete.bmr_kcal_day, places=1)
                self.assertAlmostEqual(en_rep.total_net_balance_kcal, en_rep.days[-1].cum_balance_kcal, places=1)

            # Archive, then edit shared/athlete_profile.yml to 205 lb: re-archiving refreshes resolved_energy.yml
            archive_trip_workspace(cfg)
            (shared / "athlete_profile.yml").write_text("body_weight_lb: 205.0\n", encoding="utf-8")
            archive_trip_workspace(cfg)
            snap_txt = (trip_dir / "energy" / "resolved_energy.yml").read_text(encoding="utf-8")
            self.assertIn("205.0", snap_txt)

    def test_psychrometrics_calibration_shuttle_hr_scenarios_and_gpx_kinematics(self) -> None:
        """Verify Magnus-Tetens pole/reference, symmetric calibration, shuttle HR, scenarios, and GPX moving speed."""
        # F-14: Closed-form Magnus-Tetens at 68°F (20°C), 50% RH + extreme-cold pole safety
        psy_20c = calc_psychrometrics(68.0, 50.0)
        self.assertAlmostEqual(psy_20c.vpd_kpa, 1.169, places=2)
        self.assertAlmostEqual(psy_20c.dew_point_f, 48.7, places=1)
        self.assertAlmostEqual(psy_20c.abs_humidity_gm3, 8.64, places=1)
        psy_cold = calc_psychrometrics(-459.67, 50.0)
        self.assertLess(psy_cold.dew_point_f, -140.0)

        # F-16: Missing base-day scenario overlay & sweep deduplication/sorting/bounds
        patched = apply_scenario_overlay(
            {"pack": {"base_weight_lb": 15.0}, "days": {}},
            {"days": {"2026-08-11": {"terrain_factor": 1.6, "add_intake": [{"label": "Gel", "kcal": 100}]}}},
        )
        self.assertEqual(patched["days"]["2026-08-11"]["terrain_factor"], 1.6)
        self.assertEqual(parse_sweep_spec("pack_delta_lb=10,0,5,5")[1], [0.0, 5.0, 10.0])
        for bad_sw in ("pack_delta_lb=5,5", "pack_delta_lb=0:1000:1"):
            with self.assertRaises(ValueError):
                parse_sweep_spec(bad_sw)

        denver = ZoneInfo("America/Denver")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy2(REPO_ROOT / "config.yml", root / "config.yml")
            shared = root / "shared"
            shared.mkdir()
            (shared / "athlete_profile.yml").write_text("body_weight_lb: 170.0\n", encoding="utf-8")
            trip_dir = root / "trips" / "2026-10_dst-suite"
            (trip_dir / "gpx").mkdir(parents=True)
            (trip_dir / "trip.yml").write_text(
                'trip:\n  timezone: "America/Denver"\n  default_days: ["2026-10-31"]\n',
                encoding="utf-8",
            )
            (trip_dir / "fuel_log.yml").write_text("pack:\n  base_weight_lb: 16.0\ndays: {}\n", encoding="utf-8")

            # F-17: Sparse 20-min (6.9 mi) chord + 30-sec (35 m) moving step -> realistic moving speed, deduped slice, & waypoint bounds
            import gpxpy.gpx

            t_d1 = datetime(2026, 10, 31, 15, 0, tzinfo=timezone.utc)
            g_sp = gpxpy.gpx.GPX()
            trk_sp = gpxpy.gpx.GPXTrack(name="sparse")
            trk_sp.segments.append(gpxpy.gpx.GPXTrackSegment([
                gpxpy.gpx.GPXTrackPoint(37.0000, -107.0, 2500.0, t_d1),
                gpxpy.gpx.GPXTrackPoint(37.0003, -107.0, 2502.0, t_d1 + timedelta(seconds=30)),
                gpxpy.gpx.GPXTrackPoint(37.1700, -107.0, 2400.0, t_d1 + timedelta(minutes=20, seconds=30)),
            ]))
            g_sp.tracks.append(trk_sp)
            gpx_d1_p = trip_dir / "gpx" / "2026-10-31.gpx"
            gpx_d1_p.write_text(g_sp.to_xml(), encoding="utf-8")
            write_synthetic_gpx(
                trip_dir / "gpx" / "2026-11-01.gpx",
                datetime(2026, 11, 1, 15, 0, tzinfo=timezone.utc),
                [(37.17 + i * 0.002, -107.0, 2400.0 + i * 10.0) for i in range(4)],
                step_minutes=15.0,
            )

            cfg_all = load_config(root / "config.yml", trip="2026-10_dst-suite", require_trip=True)
            loaded_gpx = load_gpx_file(gpx_d1_p, cfg_all)
            self.assertLess(loaded_gpx["avg_moving_speed_mph"], 5.0)
            u_slice = slice_gpx_points_for_unit(
                loaded_gpx,
                {
                    "phase_str": "PRE+TRACK",
                    "is_offsite": False,
                    "ts_start": t_d1.timestamp() - 300.0,
                    "ts_end": t_d1.timestamp() + 20.0,
                    "items": [{"ts": t_d1.timestamp() - 300.0}, {"ts": t_d1.timestamp() + 20.0}],
                },
            )
            self.assertEqual(len(u_slice), 2)
            self.assertNotEqual(u_slice[0]["ts"], u_slice[1]["ts"])

            wpt_csv = root / "waypoints.csv"
            wpt_csv.write_text("name,lat,lon,ele_ft\nBadLat,95.0,-107.0,8000\nNaNEle,37.1,-107.0,nan\nGood,37.1,-107.0,8100\n", encoding="utf-8")
            self.assertEqual([w["name"] for w in load_optional_waypoints(wpt_csv)], ["Good"])

            # F-16: default_days=["2026-10-31"] honored by run_scenario_comparison & run_parameter_sweep
            sc_res = run_scenario_comparison(cfg_all, adhoc_overlay={"pack_delta_lb": 5.0})
            self.assertEqual([d.date_str for d in sc_res[0].report.days], ["2026-10-31"])
            sw_res = run_parameter_sweep(cfg_all, "pack_delta_lb=0,5")
            self.assertGreater(sw_res.avg_kcal_per_unit, 0.0)

            # F-14 & F-15 across both days (clearing default_days): symmetric calibration, DST dawn chill, shuttle HR & midnight kcal
            (trip_dir / "trip.yml").write_text('trip:\n  timezone: "America/Denver"\n', encoding="utf-8")
            cfg_two = load_config(root / "config.yml", trip="2026-10_dst-suite", require_trip=True)
            with TelemetryDB(shared / "telemetry.sqlite", create=True) as db:
                # 150 quiet indoor co-located pairs 2 days after trip: Sensor A=71.0°F, Sensor B=69.0°F (true mean=70.0°F)
                cal_t0 = dt_to_utc_ms(datetime(2026, 11, 4, 12, 0, tzinfo=timezone.utc))
                wx_rows = []
                for m in range(150):
                    wx_rows.append(WeatherRow("a", cal_t0 + m * 60_000, 71.0, 42.0))
                    wx_rows.append(WeatherRow("b", cal_t0 + m * 60_000, 69.0, 40.0))
                # Trail readings on 2026-10-31: A=61.0°F, B=59.0°F -> symmetric calibration gives 60.0°F ambient!
                t1_ms = dt_to_utc_ms(t_d1)
                wx_rows.extend([WeatherRow("a", t1_ms, 61.0, 31.0), WeatherRow("b", t1_ms, 59.0, 29.0)])
                # DST fall-back morning 2026-11-01: 05:45 MST (12:45Z, 28°F) vs 07:00 MST (14:00Z, 27.5°F post-dawn chill)
                m0545 = dt_to_utc_ms(datetime(2026, 11, 1, 5, 45, tzinfo=denver))
                m0700 = dt_to_utc_ms(datetime(2026, 11, 1, 7, 0, tzinfo=denver))
                wx_rows.extend([WeatherRow("a", m0545, 29.0, 60.0), WeatherRow("b", m0545, 27.0, 58.0)])
                wx_rows.extend([WeatherRow("a", m0700, 28.5, 60.0), WeatherRow("b", m0700, 26.5, 58.0)])
                db.upsert_weather_samples(wx_rows)

                # Day 1 steps during 30s walking step (60 steps), 0 steps during 20m shuttle; HR 145 walking vs 195 car spike
                db.upsert_bio_steps([BioStepRow(t1_ms, t1_ms + 30_000, "garmin_watch", 60)])
                db.upsert_bio_samples([
                    BioSampleRow(t1_ms + 15_000, "garmin_watch", "hr_bpm", 145.0),
                    BioSampleRow(t1_ms + 600_000, "garmin_watch", "hr_bpm", 195.0),
                ])
                # Afternoon camp nap 14:00..15:00 MDT on 2026-10-31 + midnight-spanning 2h activity (23:00..01:00 MDT, 600 kcal)
                nap_s = dt_to_utc_ms(datetime(2026, 10, 31, 14, 0, tzinfo=denver))
                act_mid_s = dt_to_utc_ms(datetime(2026, 10, 31, 23, 0, tzinfo=denver))
                db.upsert_bio_sleep([BioSleepRow(nap_s, nap_s + 3_600_000, "garmin_watch", "light")])
                db.upsert_bio_activities([
                    BioActivityRow("mid_1", "garmin_watch", act_mid_s, act_mid_s + 2 * 3_600_000, sport="hiking", active_kcal=600)
                ])

            wx_rep = analyze_trip_weather(cfg_two)
            self.assertIsNotNone(wx_rep)
            if wx_rep is not None:
                self.assertAlmostEqual(wx_rep.days[0].trail_avg_f, 60.0, places=1)
                self.assertEqual(len(wx_rep.nights), 1)
                self.assertAlmostEqual(wx_rep.nights[0].post_dawn_low_f or 0.0, 27.5, places=1)

            bio_rep = analyze_trip_biometrics(cfg_two)
            self.assertIsNotNone(bio_rep)
            if bio_rep is not None:
                self.assertEqual(bio_rep.days[0].trail_hr_max, 145.0)
                self.assertAlmostEqual(bio_rep.days[0].sleep_total_min, 60.0, places=1)
                self.assertAlmostEqual(bio_rep.days[0].garmin_active_kcal or 0.0, 300.0, places=1)
                self.assertAlmostEqual(bio_rep.days[1].garmin_active_kcal or 0.0, 300.0, places=1)

            # Malformed row tolerance in load_biometrics_slices_dir
            b_slice_dir = root / "bad_bio_slices"
            b_slice_dir.mkdir()
            (b_slice_dir / "biometrics_samples.csv").write_text(
                "Timestamp_UTC,Source,Metric,Value\n"
                "not-a-date,garmin_watch,hr_bpm,120\n"
                "2026-10-31T15:00:00Z,garmin_watch,hr_bpm,nan\n"
                "2026-10-31T15:05:00Z,garmin_watch,hr_bpm,132.5\n",
                encoding="utf-8",
            )
            sliced = load_biometrics_slices_dir(b_slice_dir)
            self.assertIsNotNone(sliced)
            if sliced is not None:
                self.assertEqual(len(sliced[1]), 1)
                self.assertEqual(sliced[1][0].value, 132.5)


if __name__ == "__main__":
    unittest.main()
