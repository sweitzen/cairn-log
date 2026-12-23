"""
cairn-log :: Looney LCDA Metabolic Model & Energy Pipeline Tests
================================================================

Verifies:
  - Looney LCDA metabolic physics (J-shaped downhill curve, heavy pack load
    scaling, unified standing cost, and Mifflin-St Jeor BMR).
  - Shared ``shared/athlete_profile.yml`` + ``shared/food_catalog.yml`` layering
    with per-trip ``trips/<slug>/fuel_log.yml`` overrides.
  - Instantaneous pack-weight state machine (food net/packaging trash decay,
    water refills & mix deductions, trash drops, food giveaways, and gear drops).
  - Full ``cairn energy`` CLI pipeline: ``energy_log.md``, 3-panel
    ``energy_chart.png``, ``_resolved_energy.yml`` snapshot, hourly wide CSV,
    ``manifest.md`` injection, ``Energy_Summary`` / ``Energy_Hourly`` Excel tabs,
    ``trip_summary_input.md``, and ``cairn status``.
"""

from __future__ import annotations

import io
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path

from openpyxl import load_workbook

from tests._helpers import REPO_ROOT, _ensure_gpxpy_available, _make_geotagged_jpg

_ensure_gpxpy_available()


class TestEnergyEngineAndPipeline(unittest.TestCase):
    """Unit and end-to-end integration tests for ``core/energy.py`` and ``cairn energy``."""

    def test_looney_lcda_physics_and_bmr(self) -> None:
        """Verify Looney LCDA J-shaped downhill curve, load-ratio scaling, and Mifflin-St Jeor BMR."""
        from cairn_log.core.energy import AthleteProfile, keytel_hr_kcal_per_min, looney_lcda_w_per_kg

        ath = AthleteProfile(body_weight_lb=165.0, height_in=65.0, age=56, sex="male")
        self.assertAlmostEqual(ath.bmr_kcal_day, 1505.2, delta=2.0)

        m_rest = ath.m_rest_w_per_kg
        w_flat = looney_lcda_w_per_kg(1.0, 0.0, 0.25, 1.2, m_rest)
        w_up15 = looney_lcda_w_per_kg(1.0, 15.0, 0.25, 1.2, m_rest)
        w_dn10 = looney_lcda_w_per_kg(1.0, -10.0, 0.25, 1.2, m_rest)
        w_dn30 = looney_lcda_w_per_kg(1.0, -30.0, 0.25, 1.2, m_rest)
        w_unloaded = looney_lcda_w_per_kg(1.0, 0.0, 0.0, 1.2, m_rest)

        self.assertGreater(w_up15, w_flat)
        self.assertLess(w_dn10, w_flat)
        self.assertGreater(w_dn30, w_dn10)
        self.assertGreater(w_flat, w_unloaded)

        hr_kcal_min = keytel_hr_kcal_per_min(135.0, ath)
        self.assertGreater(hr_kcal_min, 7.0)
        self.assertLess(hr_kcal_min, 15.0)

    def test_energy_full_workflow_shared_catalog_pack_decay_tef_excel_and_manifest(self) -> None:
        """Verify shared profile/catalog layering, pack/trash/water state, TEF, chart, Excel & manifest."""
        from cairn_log.cli import main as cli_main
        from cairn_log.config import load_config
        from cairn_log.core.energy import analyze_trip_energy

        orig_cwd = Path.cwd()
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            ws = t / "repo_energy"
            ws.mkdir()
            shutil.copy2(REPO_ROOT / "config.yml", ws / "config.yml")
            shared = ws / "shared"
            shared.mkdir()

            (shared / "athlete_profile.yml").write_text(
                "body_weight_lb: 165.0\nheight_in: 65.0\nage: 56\nsex: male\n",
                encoding="utf-8",
            )
            (shared / "food_catalog.yml").write_text(
                "items:\n"
                "  recpak_coffee:\n"
                "    label: 'RecPak: Coffee'\n"
                "    gross_g: 188.0\n"
                "    net_g: 166.0\n"
                "    kcal: 700\n"
                "    carbs_g: 87\n"
                "    fat_g: 19\n"
                "    protein_g: 43\n"
                "    sodium_mg: 590\n"
                "    caffeine_mg: 100\n"
                "    water_mix_ml: 350\n"
                "  macadamia_dough:\n"
                "    label: 'Macadamia Trail Dough'\n"
                "    gross_g: 75.0\n"
                "    net_g: 70.0\n"
                "    kcal: 400\n"
                "    carbs_g: 20\n"
                "    fat_g: 34\n"
                "    protein_g: 14\n"
                "    sodium_mg: 270\n"
                "    water_mix_ml: 0\n",
                encoding="utf-8",
            )

            photos_d1 = t / "ext_photos" / "2026-11-22"
            photos_d2 = t / "ext_photos" / "2026-11-23"
            for i in range(6):
                dt1 = datetime(2026, 11, 22, 10, 0) + timedelta(minutes=i * 30)
                _make_geotagged_jpg(
                    photos_d1 / f"20261122_{dt1:%H%M%S}.jpg",
                    dt1.strftime("%Y:%m:%d %H:%M:%S"),
                    36.0600 + i * 0.004,
                    -112.2100 - i * 0.002,
                    alt_m=2000.0 - i * 80.0,
                )
                dt2 = datetime(2026, 11, 23, 8, 0) + timedelta(minutes=i * 30)
                _make_geotagged_jpg(
                    photos_d2 / f"20261123_{dt2:%H%M%S}.jpg",
                    dt2.strftime("%Y:%m:%d %H:%M:%S"),
                    36.0800 + i * 0.004,
                    -112.2200 + i * 0.002,
                    alt_m=1600.0 + i * 110.0,
                )

            try:
                os.chdir(ws)
                buf = io.StringIO()
                with redirect_stdout(buf):
                    self.assertEqual(
                        cli_main([
                            "init", "2026-11-22-energy-test",
                            "--tz", "America/Phoenix", "--tz-label", "MST",
                            "--photos", str(photos_d1), str(photos_d2),
                            "--with-fuel-log",
                        ]),
                        0,
                    )
                    trip_dir = ws / "trips" / "2026-11-22-energy-test"
                    self.assertTrue((trip_dir / "fuel_log.yml").is_file())

                    self.assertEqual(cli_main(["synth", "--all", "--mode", "breadcrumb", "--elevation", "exif"]), 0)

                    (trip_dir / "fuel_log.yml").write_text(
                        "schema_version: 1\n"
                        "pack:\n"
                        "  base_weight_lb: 15.0\n"
                        "  food_container_lb: 1.0\n"
                        "  initial_water_l: 3.0\n"
                        "  max_water_capacity_l: 7.2\n"
                        "  default_terrain_factor: 1.20\n"
                        "  rest_pack_off: true\n"
                        "days:\n"
                        "  '2026-11-22':\n"
                        "    terrain_factor: 1.25\n"
                        "    intake:\n"
                        "      - label: 'Town breakfast'\n"
                        "        phase: pre_hike\n"
                        "        carried: false\n"
                        "        kcal: 1500\n"
                        "        carbs_g: 160\n"
                        "        fat_g: 60\n"
                        "        protein_g: 70\n"
                        "      - item: recpak_coffee\n"
                        "        qty: 2\n"
                        "        phase: trail\n"
                        "      - item: macadamia_dough\n"
                        "        qty: 1\n"
                        "        time: '18:30'\n"
                        "    water:\n"
                        "      - time: '14:00'\n"
                        "        location: 'Camp Spring'\n"
                        "        refill_to_l: 4.0\n"
                        "        trash_drop: true\n"
                        "    pack_events:\n"
                        "      - time: '16:00'\n"
                        "        kind: food_giveaway\n"
                        "        delta_lb: -0.25\n"
                        "        note: 'Shared spare snacks'\n"
                        "  '2026-11-23':\n"
                        "    terrain_factor: 1.20\n"
                        "    intake:\n"
                        "      - item: recpak_coffee\n"
                        "        qty: 2\n"
                        "        phase: trail\n"
                        "      - item: macadamia_dough\n"
                        "        qty: 1\n"
                        "        phase: camp\n"
                        "    water:\n"
                        "      - time: '11:30'\n"
                        "        location: 'Trailhead'\n"
                        "        trash_drop: true\n",
                        encoding="utf-8",
                    )

                    self.assertEqual(cli_main(["energy", "--dry-run", "--chart"]), 0)
                    self.assertFalse((trip_dir / "output" / "energy_log.md").exists())

                    wide_csv = trip_dir / "output" / "energy_1h.csv"
                    self.assertEqual(
                        cli_main(["energy", "--chart", "--archive-snapshot", "--export-wide", str(wide_csv)]),
                        0,
                    )
                    self.assertTrue((trip_dir / "output" / "energy_log.md").is_file())
                    self.assertTrue((trip_dir / "output" / "energy_chart.png").is_file())
                    self.assertTrue((trip_dir / "output" / "_resolved_energy.yml").is_file())
                    self.assertTrue(wide_csv.is_file())

                    cfg = load_config(ws / "config.yml", trip=str(trip_dir))
                    rep_tef = analyze_trip_energy(cfg)
                    rep_notef = analyze_trip_energy(cfg, include_tef=False)
                    self.assertIsNotNone(rep_tef)
                    self.assertIsNotNone(rep_notef)
                    self.assertAlmostEqual(rep_tef.total_tef_kcal, rep_tef.total_intake_kcal * 0.10, delta=0.5)
                    self.assertAlmostEqual(
                        rep_tef.total_tdee_kcal - rep_notef.total_tdee_kcal,
                        rep_tef.total_tef_kcal,
                        delta=0.5,
                    )
                    self.assertGreater(rep_tef.days[0].trail_active_kcal, 100.0)
                    self.assertGreater(rep_tef.days[1].trail_active_kcal, rep_tef.days[0].trail_active_kcal)
                    self.assertLess(rep_tef.pack_end_lb, rep_tef.pack_start_lb)

                    self.assertEqual(cli_main(["units", "--all"]), 0)
                    m1 = (trip_dir / "output" / "2026-11-22" / "_review" / "manifest.md").read_text(encoding="utf-8")
                    self.assertIn("## Energy & Pack Weight", m1)
                    self.assertIn("**Energy Cue:**", m1)

                    self.assertEqual(cli_main(["units", "--day", "1", "--no-copy", "--no-energy"]), 0)
                    m1_no = (trip_dir / "output" / "2026-11-22" / "_review" / "manifest.md").read_text(encoding="utf-8")
                    self.assertNotIn("## Energy & Pack Weight", m1_no)

                    self.assertEqual(cli_main(["excel", "--local-only", "--energy-hourly"]), 0)
                    wb = load_workbook(trip_dir / "output" / "gpx_tracks.xlsx")
                    self.assertIn("Energy_Summary", wb.sheetnames)
                    self.assertIn("Energy_Hourly", wb.sheetnames)
                    self.assertEqual(wb["Energy_Summary"].max_row, 3)
                    self.assertEqual(wb["Energy_Hourly"].max_row, 49)

                    self.assertEqual(cli_main(["excel", "--local-only", "--no-energy"]), 0)
                    wb2 = load_workbook(trip_dir / "output" / "gpx_tracks.xlsx")
                    self.assertNotIn("Energy_Summary", wb2.sheetnames)
                    self.assertNotIn("Energy_Hourly", wb2.sheetnames)

                    self.assertEqual(cli_main(["bundle", "--for-summary"]), 0)
                    sum_in = (trip_dir / "output" / "_bundles" / "trip_summary_input.md").read_text(encoding="utf-8")
                    self.assertIn("## Trip Energy, Fueling & Pack-Weight Summary", sum_in)

                    buf_status = io.StringIO()
                    with redirect_stdout(buf_status):
                        self.assertEqual(cli_main(["status"]), 0)
                    self.assertIn("Energy       : fuel_log.yml", buf_status.getvalue())
            finally:
                os.chdir(orig_cwd)


    def test_water_remaining_anchors_and_dense_short_step_grade(self) -> None:
        """Verify ``remaining_l`` pins water levels without hitting zero and short GPX steps preserve climb grade."""
        from datetime import timezone
        from cairn_log.config import load_config
        from cairn_log.core.energy import analyze_trip_energy

        mst = timezone(timedelta(hours=-7))
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            shutil.copy2(REPO_ROOT / "config.yml", t / "config.yml")
            (t / "shared").mkdir()
            (t / "shared" / "athlete_profile.yml").write_text(
                "body_weight_lb: 165.0\nheight_in: 65.0\nage: 56\nsex: male\n",
                encoding="utf-8",
            )
            td = t / "trips" / "2026-11-28-dense-test"
            td.mkdir(parents=True)
            (td / "fuel_log.yml").write_text(
                "schema_version: 1\n"
                "pack:\n"
                "  base_weight_lb: 14.4\n"
                "  food_container_lb: 1.0\n"
                "  initial_water_l: 4.0\n"
                "  max_water_capacity_l: 8.2\n"
                "  initial_food_gross_lb: 5.0\n"
                "days:\n"
                "  '2026-11-28':\n"
                "    terrain_factor: 1.20\n"
                "    water:\n"
                "      - time: '10:00'\n"
                "        location: 'Horn Creek'\n"
                "        remaining_l: 3.2\n"
                "        refill_to_l: 7.2\n"
                "      - time: '12:00'\n"
                "        location: 'Camp'\n"
                "        remaining_l: 6.0\n"
                "    pack_events:\n"
                "      - time: '11:00'\n"
                "        kind: trash_drop\n"
                "        delta_lb: -1.5\n"
                "    intake: []\n",
                encoding="utf-8",
            )

            # Build dense 10-ft-step steep climb (300 pts over 0.57 mi, +600 ft -> ~20% grade, every step < 15 ft!)
            t0 = datetime(2026, 11, 28, 8, 0, tzinfo=mst)
            pts = []
            for k in range(301):
                tk = t0 + timedelta(seconds=k * 12)  # 1 hour total, 10 ft per 12s step (~0.57 mph)
                pts.append({
                    "lat": 36.06 + (k * 0.0000274),  # ~3.05 m (~10 ft) per step
                    "lon": -112.20,
                    "ele_ft": 3500.0 + k * 2.0,      # +600 ft total (~20% grade)
                    "time_utc": tk.astimezone(timezone.utc),
                    "ts": tk.timestamp(),
                })
            # Flat control track with identical horizontal speed & step spacing
            pts_flat = [{**p, "ele_ft": 3500.0} for p in pts]

            orig_cwd = Path.cwd()
            try:
                os.chdir(t)
                cfg = load_config(t / "config.yml", trip=str(td))
                rep_climb = analyze_trip_energy(cfg, gpx_tracks=[{"date_local": "2026-11-28", "route_title": "Climb", "points": pts}])
                rep_flat = analyze_trip_energy(cfg, gpx_tracks=[{"date_local": "2026-11-28", "route_title": "Flat", "points": pts_flat}])
            finally:
                os.chdir(orig_cwd)
            self.assertIsNotNone(rep_climb)
            self.assertIsNotNone(rep_flat)

            # Rolling-window grade must yield substantially higher active climb burn than flat control
            self.assertGreater(rep_climb.days[0].trail_active_kcal, rep_flat.days[0].trail_active_kcal + 100.0)

            # Water level must stay strictly anchored (never drops to 0; hits 3.2 before refill & 7.2 after)
            st_before = rep_climb.evaluate_pack_at(datetime(2026, 11, 28, 9, 59, tzinfo=mst).timestamp())
            st_after = rep_climb.evaluate_pack_at(datetime(2026, 11, 28, 10, 1, tzinfo=mst).timestamp())
            st_camp = rep_climb.evaluate_pack_at(datetime(2026, 11, 28, 11, 59, tzinfo=mst).timestamp())
            self.assertIsNotNone(st_before)
            self.assertIsNotNone(st_after)
            self.assertIsNotNone(st_camp)
            w_before = st_before.water_lb * 0.45359237
            w_after = st_after.water_lb * 0.45359237
            w_camp = st_camp.water_lb * 0.45359237
            # Post-finish water drain must freeze after 12:00 camp end (still 6.0 L at 23:00!)
            st_late = rep_climb.evaluate_pack_at(datetime(2026, 11, 28, 23, 0, tzinfo=mst).timestamp())
            self.assertIsNotNone(st_late)
            self.assertAlmostEqual(st_late.water_lb * 0.45359237, 6.0, delta=0.05)
            self.assertAlmostEqual(w_before, 3.2, delta=0.1)
            self.assertAlmostEqual(w_after, 7.2, delta=0.1)
            self.assertAlmostEqual(w_camp, 6.0, delta=0.1)

            # Stacked pack bands never invert even after a -1.5 lb trash drop
            for hr in rep_climb.hourly_rows:
                self.assertGreaterEqual(hr.pack_weight_lb + 1e-6, hr.base_weight_lb + hr.food_rem_lb + hr.trash_lb)


    def test_scenarios_what_if_compare_and_numeric_sweep(self) -> None:
        """Verify named scenarios (with extends), ad-hoc --what-if, --compare chart, --sweep curve & isolation."""
        from datetime import timezone
        from cairn_log.cli import main as cli_main
        from cairn_log.core.energy_scenarios import SWEEP_PARAM_SPECS, format_param_with_unit, parse_sweep_spec

        # Verify range & list sweep syntax parsing
        p1, v1 = parse_sweep_spec("base_weight_lb=10,12,14.4,18")
        self.assertEqual(p1, "base_weight_lb")
        self.assertEqual(v1, [10.0, 12.0, 14.4, 18.0])
        p2, v2 = parse_sweep_spec("eta=1.0:1.4:0.2")
        self.assertEqual(p2, "terrain_factor")
        self.assertEqual(v2, [1.0, 1.2, 1.4])
        pretty_tf, unit_tf = SWEEP_PARAM_SPECS["terrain_factor"]
        self.assertEqual(format_param_with_unit(pretty_tf, unit_tf), "Terrain Factor (η)")

        mst = timezone(timedelta(hours=-7))
        orig_cwd = Path.cwd()
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            shutil.copy2(REPO_ROOT / "config.yml", t / "config.yml")
            (t / "shared").mkdir()
            (t / "shared" / "athlete_profile.yml").write_text(
                "body_weight_lb: 165.0\nheight_in: 65.0\nage: 56\nsex: male\n",
                encoding="utf-8",
            )
            (t / "shared" / "food_catalog.yml").write_text(
                "items:\n"
                "  recpak_coffee:\n"
                "    label: 'RecPak: Coffee'\n"
                "    gross_g: 188.0\n"
                "    net_g: 166.0\n"
                "    kcal: 700\n"
                "    carbs_g: 87\n"
                "    fat_g: 19\n"
                "    protein_g: 43\n"
                "    water_mix_ml: 350\n"
                "  macadamia_dough:\n"
                "    label: 'Macadamia Dough'\n"
                "    gross_g: 75.0\n"
                "    net_g: 70.0\n"
                "    kcal: 400\n"
                "    carbs_g: 20\n"
                "    fat_g: 34\n"
                "    protein_g: 14\n"
                "    water_mix_ml: 0\n"
                "  skratch_super_high_carb:\n"
                "    label: 'Skratch Super High-Carb'\n"
                "    gross_g: 56.0\n"
                "    net_g: 53.0\n"
                "    kcal: 200\n"
                "    carbs_g: 50\n"
                "    water_mix_ml: 600\n",
                encoding="utf-8",
            )

            td = t / "trips" / "2026-11-28-scen-test"
            (td / "gpx").mkdir(parents=True)
            (td / "output").mkdir(parents=True)
            (td / "trip.yml").write_text("trip:\n  timezone: America/Phoenix\n  timezone_label: MST\n", encoding="utf-8")

            # Write a 1-day GPX 1.1 climb track
            gpx_lines = [
                '<?xml version="1.0" encoding="UTF-8"?>',
                '<gpx version="1.1" creator="test" xmlns="http://www.topografix.com/GPX/1/1">',
                "  <trk><name>Test Climb</name><trkseg>",
            ]
            t0 = datetime(2026, 11, 28, 8, 0, tzinfo=mst)
            for k in range(41):
                tk = (t0 + timedelta(minutes=k * 3)).astimezone(timezone.utc)
                lat = 36.0600 + k * 0.001
                ele_m = 1000.0 + k * 15.0
                gpx_lines.append(
                    f'    <trkpt lat="{lat:.6f}" lon="-112.200000"><ele>{ele_m:.1f}</ele><time>{tk:%Y-%m-%dT%H:%M:%SZ}</time></trkpt>'
                )
            gpx_lines.extend(["  </trkseg></trk>", "</gpx>"])
            (td / "gpx" / "20261128-test-climb.gpx").write_text("\n".join(gpx_lines), encoding="utf-8")

            (td / "fuel_log.yml").write_text(
                "schema_version: 1\n"
                "pack:\n"
                "  base_weight_lb: 14.4\n"
                "  food_container_lb: 1.0\n"
                "  initial_water_l: 4.0\n"
                "  max_water_capacity_l: 8.0\n"
                "  default_terrain_factor: 1.20\n"
                "  initial_food_gross_lb: 5.0\n"
                "days:\n"
                "  '2026-11-28':\n"
                "    terrain_factor: 1.20\n"
                "    water:\n"
                "      - time: '10:00'\n"
                "        location: 'Summit'\n"
                "        remaining_l: 2.5\n"
                "    pack_events:\n"
                "      - time: '11:00'\n"
                "        kind: food_giveaway\n"
                "        delta_lb: -1.0\n"
                "    intake:\n"
                "      - label: 'Town breakfast'\n"
                "        phase: pre_hike\n"
                "        carried: false\n"
                "        kcal: 800\n"
                "      - item: recpak_coffee\n"
                "        qty: 3\n"
                "        phase: trail\n"
                "      - item: macadamia_dough\n"
                "        qty: 2\n"
                "        phase: trail\n"
                "scenarios:\n"
                "  lean_recpaks:\n"
                "    label: '3 RecPaks Only'\n"
                "    pack:\n"
                "      initial_food_gross_lb: null\n"
                "      food_container_lb: 0.75\n"
                "    intake_rules:\n"
                "      keep_items: [recpak_coffee]\n"
                "      keep_off_pack: true\n"
                "    drop_pack_events: [food_giveaway]\n"
                "  lean_plus_carbs:\n"
                "    label: '3 RecPaks + Climb Carbs'\n"
                "    extends: lean_recpaks\n"
                "    days:\n"
                "      '2026-11-28':\n"
                "        add_intake:\n"
                "          - item: skratch_super_high_carb\n"
                "            qty: 2\n"
                "            phase: trail\n",
                encoding="utf-8",
            )

            try:
                os.chdir(t)
                buf = io.StringIO()
                with redirect_stdout(buf):
                    # 1. Named --compare (all scenarios) + overlay chart
                    self.assertEqual(cli_main(["energy", "--compare", "--chart"]), 0)
                    # Canonical output/energy_log.md must NOT be created by --compare
                    self.assertFalse((td / "output" / "energy_log.md").exists())
                    comp_md = td / "output" / "_scenarios" / "energy_compare.md"
                    comp_png = td / "output" / "_scenarios" / "energy_compare.png"
                    self.assertTrue(comp_md.is_file())
                    self.assertTrue(comp_png.is_file())
                    comp_txt = comp_md.read_text(encoding="utf-8")
                    self.assertIn("Baseline (Actual)", comp_txt)
                    self.assertIn("3 RecPaks Only", comp_txt)
                    self.assertIn("3 RecPaks + Climb Carbs", comp_txt)

                    # 2. Ad-hoc --what-if CLI override (--drop-items + --base-weight-lb)
                    self.assertEqual(
                        cli_main(["energy", "--what-if", "--drop-items", "macadamia_dough", "--base-weight-lb", "11.0", "--dry-run"]),
                        0,
                    )

                    # 3. Numeric --sweep + sensitivity chart
                    self.assertEqual(
                        cli_main(["energy", "--sweep", "base_weight_lb=10,14.4,20", "--chart"]),
                        0,
                    )
                    sw_md = td / "output" / "_scenarios" / "energy_sweep_base_weight_lb.md"
                    sw_png = td / "output" / "_scenarios" / "energy_sweep_base_weight_lb.png"
                    self.assertTrue(sw_md.is_file())
                    self.assertTrue(sw_png.is_file())
                    self.assertIn("Average Sensitivity:", sw_md.read_text(encoding="utf-8"))
                    # Still zero canonical files touched
                    self.assertFalse((td / "output" / "energy_log.md").exists())
            finally:
                os.chdir(orig_cwd)


    def test_dst_partial_hour_eod_food_nas_snapshot_vehicle_steps_and_garmin_fit_kcal(self) -> None:
        """Verify 25h DST day, proportional partial-hour camp burn, EOD food/trash, NAS snapshot, step-vehicle check & Garmin FIT kcal."""
        from datetime import timezone
        from zoneinfo import ZoneInfo
        from openpyxl import load_workbook
        from cairn_log.adapters.garmin_fit import parse_garmin_fit_messages
        from cairn_log.cli import main as cli_main
        from cairn_log.config import load_config
        from cairn_log.core.biometrics import archive_biometrics_slice, analyze_trip_biometrics
        from cairn_log.core.energy import (
            RESOLVED_ENERGY_SNAPSHOT_FILENAME,
            analyze_trip_energy,
            format_energy_log_markdown,
            save_resolved_energy_snapshot,
        )
        from cairn_log.core.telemetry_db import BioStepRow, DeviceRecord, TelemetryDB, dt_to_utc_ms

        denver = ZoneInfo("America/Denver")  # 2026-11-01 is a 25-hour DST fall-back day!
        orig_cwd = Path.cwd()
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            shutil.copy2(REPO_ROOT / "config.yml", t / "config.yml")
            (t / "shared").mkdir()
            (t / "shared" / "athlete_profile.yml").write_text(
                "body_weight_lb: 165.0\nheight_in: 65.0\nage: 56\nsex: male\n",
                encoding="utf-8",
            )
            (t / "shared" / "food_catalog.yml").write_text(
                "items:\n"
                "  recpak_chocolate:\n"
                "    label: 'RecPak: Chocolate'\n"
                "    gross_g: 188.0\n"
                "    net_g: 166.0\n"
                "    kcal: 700\n"
                "    carbs_g: 86\n"
                "    fat_g: 20\n"
                "    protein_g: 43\n"
                "    water_mix_ml: 0\n",
                encoding="utf-8",
            )

            td = t / "trips" / "2026-11-01-dst-garmin"
            (td / "gpx").mkdir(parents=True)
            (td / "output").mkdir(parents=True)
            (td / "trip.yml").write_text(
                "trip:\n  timezone: America/Denver\n  timezone_label: MDT\n",
                encoding="utf-8",
            )

            # Build a GPX track on 2026-11-01 ending at 14:50 local (partial hour: 50m trail + 10m camp)
            # First 15 min: fast trail run at ~8.6 mph (will have high step count -> NOT vehicle!)
            # Next 35 min: hike to camp at ~2.0 mph
            t_start = datetime(2026, 11, 1, 14, 0, tzinfo=denver)
            t_run_end = datetime(2026, 11, 1, 14, 15, tzinfo=denver)
            t_end = datetime(2026, 11, 1, 14, 50, tzinfo=denver)

            gpx_lines = [
                '<?xml version="1.0" encoding="UTF-8"?>',
                '<gpx version="1.1" creator="test" xmlns="http://www.topografix.com/GPX/1/1">',
                "  <trk><name>DST Ridge Run</name><trkseg>",
            ]
            lat_cur = 39.7000
            # 15-min run leg: ~2.15 mi (~0.0311 deg lat)
            for k in range(16):
                tk = (t_start + timedelta(minutes=k)).astimezone(timezone.utc)
                lat = lat_cur + (k / 15.0) * 0.0311
                gpx_lines.append(
                    f'    <trkpt lat="{lat:.6f}" lon="-105.000000"><ele>1800.0</ele><time>{tk:%Y-%m-%dT%H:%M:%SZ}</time></trkpt>'
                )
            lat_cur += 0.0311
            # 35-min hike leg: ~1.15 mi (~0.0167 deg lat)
            for k in range(1, 36):
                tk = (t_run_end + timedelta(minutes=k)).astimezone(timezone.utc)
                lat = lat_cur + (k / 35.0) * 0.0167
                gpx_lines.append(
                    f'    <trkpt lat="{lat:.6f}" lon="-105.000000"><ele>{1800.0 + k * 2.0:.1f}</ele><time>{tk:%Y-%m-%dT%H:%M:%SZ}</time></trkpt>'
                )
            gpx_lines.extend(["  </trkseg></trk>", "</gpx>"])
            (td / "gpx" / "20261101-dst-run.gpx").write_text("\n".join(gpx_lines), encoding="utf-8")

            # Camp dinner happens at 18:30 AFTER GPX end (14:50) -> food_end_lb & trash_end_lb must reflect it!
            (td / "fuel_log.yml").write_text(
                "schema_version: 1\n"
                "pack:\n"
                "  base_weight_lb: 14.0\n"
                "  food_container_lb: 1.0\n"
                "  initial_water_l: 2.0\n"
                "days:\n"
                "  '2026-11-01':\n"
                "    intake:\n"
                "      - item: recpak_chocolate\n"
                "        qty: 1\n"
                "        phase: camp\n"
                "        time: '18:30'\n",
                encoding="utf-8",
            )

            # Populate SQLite with high-cadence running steps (3,600 steps in 14:00-14:15 -> ~1,675 steps/mi)
            # AND a Garmin FIT activity with total_calories=520 & total_resting_calories=60 -> net 460 active_kcal!
            fit_parsed = parse_garmin_fit_messages(
                {
                    "file_id_mesgs": [{"garmin_product": "fenix9"}],
                    "session_mesgs": [
                        {
                            "start_time": t_start.astimezone(timezone.utc),
                            "timestamp": t_end.astimezone(timezone.utc),
                            "total_elapsed_time": 3000.0,
                            "sport": "hiking",
                            "total_calories": 520,
                            "total_resting_calories": 60,
                        }
                    ],
                },
                source_path=t / "hike.fit",
                source_id="garmin_fenix9",
            )
            self.assertEqual(fit_parsed.activities[0].active_kcal, 460)

            db_p = t / "shared" / "telemetry.sqlite"
            with TelemetryDB(db_p, create=True) as db:
                db.register_device(DeviceRecord("garmin_fenix9", "Fenix 9", "biometrics", "garmin"))
                db.upsert_bio_steps([
                    BioStepRow(
                        start_ms=dt_to_utc_ms(t_start),
                        end_ms=dt_to_utc_ms(t_run_end),
                        source="garmin_fenix9",
                        steps=3600,
                    ),
                    BioStepRow(
                        start_ms=dt_to_utc_ms(t_run_end),
                        end_ms=dt_to_utc_ms(t_end),
                        source="garmin_fenix9",
                        steps=3200,
                    ),
                ])
                db.upsert_bio_activities(fit_parsed.activities)

            try:
                os.chdir(t)
                cfg = load_config(t / "config.yml", trip=str(td))
                rep = analyze_trip_energy(cfg)
                self.assertIsNotNone(rep)

                # 1. 25-hour DST fall-back day produces 25 hourly rows whose total_burn sums exactly to total_tdee_kcal
                self.assertEqual(len(rep.hourly_rows), 25)
                self.assertAlmostEqual(
                    sum(r.total_burn_kcal for r in rep.hourly_rows),
                    rep.total_tdee_kcal,
                    delta=0.5,
                )

                # 2. Step-corroborated vehicle screening kept the 8.6 mph trail-run segment as foot movement (0 vehicle_min)
                d0 = rep.days[0]
                self.assertEqual(d0.vehicle_min, 0.0)

                # 3. Partial trail hour (14:00-15:00: 50m trail, 10m camp) gets ~10m of camp rest (~11 kcal), NOT a full hour (~65 kcal)
                hr_14 = next(r for r in rep.hourly_rows if r.hour_local.hour == 14)
                self.assertLess(hr_14.camp_rest_kcal + hr_14.camp_active_kcal, 20.0)

                # 4. Post-hike 18:30 dinner depleted food_end_lb to 0.00 lb and accumulated 22g (0.05 lb) trash by EOD
                self.assertAlmostEqual(d0.food_end_lb, 0.0, places=2)
                self.assertAlmostEqual(d0.trash_end_lb, 22.0 / 453.59237, places=2)

                # 5. Garmin FIT net active_kcal (460) wired into report, Markdown, and Excel Energy_Summary
                self.assertTrue(rep.has_garmin)
                self.assertAlmostEqual(d0.garmin_active_kcal, 460.0, places=1)
                md_log = format_energy_log_markdown(rep)
                self.assertIn("Garmin FIT Burn", md_log)
                self.assertIn("460 kcal", md_log)

                buf = io.StringIO()
                with redirect_stdout(buf):
                    self.assertEqual(cli_main(["excel", "--local-only"]), 0)
                wb = load_workbook(td / "output" / "gpx_tracks.xlsx")
                es_headers = [cell.value for cell in wb["Energy_Summary"][1]]
                self.assertIn("Garmin_FIT_Active_kcal", es_headers)

                # 6. Archive biometrics slice (including biometrics_activities.csv) & energy snapshot,
                #    then DELETE shared/ completely to prove standalone NAS reproducibility!
                bio_rep = analyze_trip_biometrics(cfg)
                self.assertIsNotNone(bio_rep)
                archive_biometrics_slice(cfg, bio_rep)
                self.assertTrue((td / "biometrics" / "biometrics_activities.csv").is_file())
                save_resolved_energy_snapshot(rep, td / "output" / RESOLVED_ENERGY_SNAPSHOT_FILENAME)

                shutil.rmtree(t / "shared")
                cfg_nas = load_config(t / "config.yml", trip=str(td))
                rep_nas = analyze_trip_energy(cfg_nas)
                self.assertIsNotNone(rep_nas)
                self.assertAlmostEqual(rep_nas.total_tdee_kcal, rep.total_tdee_kcal, places=2)
                self.assertAlmostEqual(rep_nas.days[0].garmin_active_kcal, 460.0, places=1)
            finally:
                os.chdir(orig_cwd)


if __name__ == "__main__":
    unittest.main()
