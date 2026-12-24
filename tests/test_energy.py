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
  4. Durable ``trips/<slug>/energy/resolved_energy.yml`` archival snapshot
     (leaving ``output/`` free of ``_resolved_energy.yml``) and standalone reload
  5. ``cairn energy scenario`` and ``cairn energy sweep`` CLI workflows
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest

from tests.helpers import REPO_ROOT, ensure_gpxpy_available, run_cli_quiet, write_synthetic_gpx

from cairn_log.config import load_config
from cairn_log.core.biometrics import analyze_trip_biometrics
from cairn_log.core.energy import (
    analyze_trip_energy,
    keytel_hr_kcal_per_min,
    looney_lcda_w_per_kg,
)
from cairn_log.core.pack_state import AthleteProfile
from cairn_log.core.telemetry_db import BioSampleRow, BioStepRow, TelemetryDB, WeatherRow, dt_to_utc_ms
from cairn_log.core.weather import analyze_trip_weather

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
        """Verify pack decay, water anchors, durable resolved_energy.yml, and scenario/sweep CLI."""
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
            self.assertTrue((trip_dir / "output" / "_energy_log.md").is_file())
            self.assertTrue((trip_dir / "output" / "_energy_chart.png").is_file())

            # Run counterfactual scenario and 1-D parameter sweep
            sc_code, _, sc_err = run_cli_quiet([
                "energy", "--config", str(root / "config.yml"),
                "scenario", "--all", "--pack-delta-lb", "5.0", "--label", "+5 lb Camera Rig",
            ])
            self.assertEqual(sc_code, 0, sc_err)
            self.assertTrue((trip_dir / "output" / "_energy_scenarios.md").is_file())
            self.assertTrue((trip_dir / "output" / "_energy_scenarios_chart.png").is_file())

            sw_code, _, sw_err = run_cli_quiet([
                "energy", "--config", str(root / "config.yml"),
                "sweep", "--param", "pack_delta_lb=-6:6:6",
            ])
            self.assertEqual(sw_code, 0, sw_err)
            self.assertTrue((trip_dir / "output" / "_energy_sweep_pack_delta_lb.md").is_file())

            # Delete shared/*.yml and fuel_log.yml: durable energy/resolved_energy.yml must reproduce identical TDEE
            cfg_before = load_config(root / "config.yml", require_trip=True)
            rep_before = analyze_trip_energy(cfg_before)
            self.assertIsNotNone(rep_before)

            (shared / "athlete_profile.yml").unlink()
            (shared / "food_catalog.yml").unlink()
            (trip_dir / "fuel_log.yml").unlink()

            rep_after = analyze_trip_energy(cfg_before)
            self.assertIsNotNone(rep_after)
            if rep_before is not None and rep_after is not None:
                self.assertAlmostEqual(rep_after.total_tdee_kcal, rep_before.total_tdee_kcal, places=2)
                self.assertAlmostEqual(rep_after.total_intake_kcal, 1200.0, places=2)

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

            # 2026-11-01 in America/Denver spans 2026-11-01T06:00Z .. 2026-11-02T07:00Z (25 hours!)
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
                # Verify fold=0 and fold=1 01:00 local hours kept distinct step counts (110 vs 120)
                expected_steps = sum(100 + i * 10 for i in range(25))
                self.assertEqual(bio_rep.total_trip_steps, expected_steps)


if __name__ == "__main__":
    unittest.main()
