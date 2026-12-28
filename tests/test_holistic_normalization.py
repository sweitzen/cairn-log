"""
cairn-log :: Holistic Normalization, CLI Symmetry & Boundary Guard Tests
========================================================================

Verifies cross-layer normalization invariants:
  1. Strict IANA and ``UTC±HH:MM`` timezone validation across ``cairn init``
     and ``load_config`` (preserving tzdata-less fallback offsets).
  2. Physical domain bounds on ``cairn check --outlier-ft``, ``AthleteProfile``,
     ``FuelLogModel``, and counterfactual ``cairn energy scenario`` / ``sweep``.
  3. Complete public re-export surfaces on ``cairn_log.domain`` and
     ``cairn_log.config``.
  4. Symmetric empty-GPX exit behavior across ``cairn energy``, ``scenario``,
     and ``sweep`` while preserving fast failure on malformed CLI specifications.
"""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tests.helpers import REPO_ROOT, ensure_gpxpy_available, make_geotagged_jpg, run_cli_quiet, write_synthetic_gpx

import cairn_log.config as config_pkg
import cairn_log.domain as domain_pkg
from cairn_log.config import load_config, resolve_cli_path
from cairn_log.domain import constants as domain_constants
from cairn_log.domain.time_windows import validate_timezone_name

ensure_gpxpy_available()


class TestHolisticNormalization(unittest.TestCase):
    """Regression and ratchet tests for holistic normalization and CLI symmetry."""

    def test_iana_and_utc_offset_timezone_validation_across_init_and_config(self) -> None:
        """Verify misspelled IANA timezones and out-of-bounds UTC offsets fail fast while tzdata-less fallback works."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "config.yml"
            shutil.copy2(REPO_ROOT / "config.yml", cfg_path)

            for bad_tz in ("America/Denvr", "UTC+25:00", "UTC-07:99", ""):
                rc, _, err = run_cli_quiet([
                    "init", "2026-08_bad-tz", "--config", str(cfg_path), "--timezone", bad_tz,
                ])
                self.assertEqual(rc, 2, f"Expected exit 2 for --timezone {bad_tz!r}, got {rc}")
                self.assertIn("error:", err)
                self.assertFalse((root / "trips" / "2026-08_bad-tz").exists())

            rc_ok, _, err_ok = run_cli_quiet([
                "init", "2026-08_valid-tz", "--config", str(cfg_path), "--timezone", "America/Denver",
            ])
            self.assertEqual(rc_ok, 0, err_ok)
            valid_cfg = load_config(cfg_path, trip="2026-08_valid-tz", require_trip=True)
            self.assertEqual(
                valid_cfg.trip.tz.utcoffset(datetime(2026, 8, 10, 12, 0, tzinfo=timezone.utc)),
                timedelta(hours=-6),
            )

            trip_yml = root / "trips" / "2026-08_valid-tz" / "trip.yml"
            for bad_block in (
                'trip:\n  timezone: "America/Denvr"\n',
                'weather:\n  export_timezone: "Mars/Olympus"\n',
                'biometrics:\n  libreview:\n    home_timezone: "UTC+24:30"\n',
            ):
                trip_yml.write_text(bad_block, encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_config(cfg_path, trip="2026-08_valid-tz", require_trip=True)

            # Simulate a tzdata-less host where ZoneInfo raises ZoneInfoNotFoundError
            from zoneinfo import ZoneInfoNotFoundError

            def _raise_no_tzdata(key: str) -> object:
                """Simulate missing host IANA zoneinfo database during unit test."""
                raise ZoneInfoNotFoundError(key)

            with patch("cairn_log.domain.time_windows.ZoneInfo", side_effect=_raise_no_tzdata):
                clean_name, fb_tz = validate_timezone_name(
                    "America/Denver", fallback_offset_hours=-6.0, label="trip.timezone"
                )
                self.assertEqual(clean_name, "America/Denver")
                self.assertEqual(fb_tz.utcoffset(None), timedelta(hours=-6))

    def test_physical_bounds_on_outlier_threshold_athlete_pack_and_scenarios(self) -> None:
        """Verify negative or non-finite outlier thresholds and metabolic/pack parameters raise ValueError."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "config.yml"
            shutil.copy2(REPO_ROOT / "config.yml", cfg_path)
            photos = root / "photos"
            make_geotagged_jpg(photos / "IMG_01.jpg", "2026:08:10 09:00:00", 36.06, -112.14, tz_offset="+00:00")

            rc_init, _, err_init = run_cli_quiet([
                "init", "2026-08_bounds", "--config", str(cfg_path), "--source-folder", str(photos),
            ])
            self.assertEqual(rc_init, 0, err_init)
            tdir = root / "trips" / "2026-08_bounds"
            write_synthetic_gpx(
                tdir / "gpx" / "2026-08-10.gpx",
                datetime(2026, 8, 10, 8, 45, tzinfo=timezone.utc),
                [(36.06, -112.14, 2000.0), (36.07, -112.13, 2050.0)],
            )

            for bad_outlier in ("-10", "nan", "inf"):
                rc_chk, _, err_chk = run_cli_quiet(["check", "--config", str(cfg_path), "--outlier-ft", bad_outlier])
                self.assertEqual(rc_chk, 2, f"Expected exit 2 for --outlier-ft {bad_outlier}")
                self.assertIn("outlier-ft", err_chk)

            for bad_flag, bad_val in (
                ("--body-weight-lb", "-120"),
                ("--body-weight-lb", "0"),
                ("--pack-weight-lb", "-5"),
                ("--water-carry-l", "-1"),
                ("--terrain-factor", "0.1"),
                ("--terrain-factor", "-2.0"),
                ("--intake-scale", "-0.5"),
            ):
                rc_sc, _, err_sc = run_cli_quiet([
                    "energy", "scenario", "--config", str(cfg_path), bad_flag, bad_val, "--no-chart",
                ])
                self.assertEqual(rc_sc, 2, f"Expected exit 2 for {bad_flag}={bad_val}")
                self.assertIn("error:", err_sc)

            # Negative pack_delta_lb reducing an 18.0 lb base pack to 14.0 lb remains valid and reduces TDEE
            rc_ok, _, err_ok = run_cli_quiet([
                "energy", "scenario", "--config", str(cfg_path), "--pack-delta-lb", "-4.0", "--no-chart",
            ])
            self.assertEqual(rc_ok, 0, err_ok)
            sc_md = (tdir / "output" / "_energy_scenarios.md").read_text(encoding="utf-8")
            self.assertIn("What-If Scenario", sc_md)

            # Invalid athlete age or negative base_weight_lb in YAML must fail fast
            (tdir / "fuel_log.yml").write_text(
                "athlete:\n  age: 0\npack:\n  base_weight_lb: 18.0\ndays: {}\n",
                encoding="utf-8",
            )
            rc_en, _, _ = run_cli_quiet(["energy", "--config", str(cfg_path), "--no-chart"])
            self.assertEqual(rc_en, 2)

    def test_domain_and_config_package_public_exports_completeness(self) -> None:
        """Verify cairn_log.domain and cairn_log.config expose complete public constant and helper surfaces."""
        public_const_names = {
            name
            for name in dir(domain_constants)
            if not name.startswith("_") and name != "annotations" and name != "re"
        }
        self.assertEqual(set(domain_pkg.__all__), public_const_names)
        for sym in public_const_names:
            self.assertIs(getattr(domain_pkg, sym), getattr(domain_constants, sym))

        self.assertIn("build_shared_starter_templates", config_pkg.__all__)
        self.assertIn("resolve_cli_path", config_pkg.__all__)
        self.assertIsNone(resolve_cli_path(None))
        self.assertTrue(callable(config_pkg.build_shared_starter_templates))

    def test_empty_gpx_scenario_and_sweep_exit_symmetry_and_fast_spec_validation(self) -> None:
        """Verify empty-GPX trips exit 0 on energy scenario/sweep while malformed specs still exit 2."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "config.yml"
            shutil.copy2(REPO_ROOT / "config.yml", cfg_path)
            rc_init, _, err_init = run_cli_quiet(["init", "2026-08_empty-gpx", "--config", str(cfg_path)])
            self.assertEqual(rc_init, 0, err_init)

            rc_en, out_en, _ = run_cli_quiet(["energy", "--config", str(cfg_path)])
            rc_sc, out_sc, err_sc = run_cli_quiet([
                "energy", "scenario", "--pack-delta-lb", "2.0", "--config", str(cfg_path),
            ])
            rc_sw, out_sw, err_sw = run_cli_quiet([
                "energy", "sweep", "--param", "pack_delta_lb=-4:4:4", "--config", str(cfg_path),
            ])
            self.assertEqual((rc_en, rc_sc, rc_sw), (0, 0, 0), f"errs: {err_sc} / {err_sw}")
            self.assertIn("No energy telemetry computed", out_en)
            self.assertIn("No GPX tracks or athlete profile available", out_sc)
            self.assertIn("No GPX tracks or athlete profile available", out_sw)

            # Invalid --param or negative scenario body weight still fails with exit code 2 on empty GPX
            rc_bad_sw, _, _ = run_cli_quiet([
                "energy", "sweep", "--param", "unknown_param=1:2:1", "--config", str(cfg_path),
            ])
            rc_bad_sc, _, _ = run_cli_quiet([
                "energy", "scenario", "--body-weight-lb", "-50", "--config", str(cfg_path),
            ])
            self.assertEqual((rc_bad_sw, rc_bad_sc), (2, 2))

    def test_canonical_module_ownership_pruned_wrappers_and_protected_lazy_hooks(self) -> None:
        """Verify dead wrappers and post-split passthroughs are absent while protected lazy hooks remain intact."""
        from cairn_log.core import bearings, energy_scenarios, gpx_alignment, gpx_io, photo_sources, trip_plan
        from cairn_log.domain import time_windows
        import cairn_log.services as services_pkg
        from cairn_log.services import elevation as svc_elevation, ors_routing as svc_ors

        # F-03: Dead wrappers & unimplemented --time-window helpers removed
        self.assertFalse(hasattr(time_windows, "TIME_WINDOW_RE"))
        self.assertFalse(hasattr(time_windows, "parse_local_time_window"))
        self.assertFalse(hasattr(photo_sources, "format_source_summary"))
        self.assertFalse(hasattr(bearings, "extract_camera_bearing_deg"))

        # F-04: Canonical module ownership across services, gpx_io/gpx_alignment, and trip_plan/day_selectors
        self.assertNotIn("coords_in_us_3dep_bounds", services_pkg.__all__)
        with self.assertRaises(AttributeError):
            getattr(services_pkg, "coords_in_us_3dep_bounds")

        for sym in ("estimate_best_clock_offset_sec", "evaluate_photo_gpx_alignment", "load_optional_waypoints"):
            self.assertTrue(hasattr(gpx_alignment, sym))
            self.assertNotIn(sym, gpx_io.__all__)
            self.assertFalse(hasattr(gpx_io, sym))

        for sel_sym in ("select_date_strings", "select_target_days"):
            self.assertNotIn(sel_sym, trip_plan.__all__)
            self.assertFalse(hasattr(trip_plan, sel_sym))

        self.assertFalse(hasattr(energy_scenarios, "_load_filtered_tracks"))

        # Protected PEP 562 lazy service delegation boundaries remain intact
        self.assertIs(services_pkg.enrich_track_elevations, svc_elevation.enrich_track_elevations)
        self.assertIs(svc_ors.enrich_track_elevations, svc_elevation.enrich_track_elevations)

        # AST ratchet: no module in src/ or tests/ imports alignment helpers from gpx_io or selectors from trip_plan
        all_py = sorted([*(REPO_ROOT / "src" / "cairn_log").rglob("*.py"), *(REPO_ROOT / "tests").rglob("*.py")])
        alignment_syms = {"estimate_best_clock_offset_sec", "evaluate_photo_gpx_alignment", "load_optional_waypoints"}
        selector_syms = {"select_date_strings", "select_target_days"}
        for py_file in all_py:
            rel = py_file.relative_to(REPO_ROOT).as_posix()
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    names = {alias.name for alias in node.names}
                    if node.module == "cairn_log.core.gpx_io":
                        self.assertTrue(names.isdisjoint(alignment_syms), f"{rel} imports alignment helper from gpx_io")
                    if node.module == "cairn_log.core.trip_plan":
                        self.assertTrue(names.isdisjoint(selector_syms), f"{rel} imports day selector from trip_plan")
                    if node.module == "cairn_log.services":
                        self.assertNotIn("coords_in_us_3dep_bounds", names, f"{rel} imports domain geo from services")

    def test_readonly_check_bundle_receipt_synth_noop_and_sync_splits_guard(self) -> None:
        """Verify bare check/noop synth/pre-units sync-splits avoid phantom output writes while bundle writes receipt."""
        from cairn_log.domain.yaml_io import load_yaml_file

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "config.yml"
            shutil.copy2(REPO_ROOT / "config.yml", cfg_path)
            empty_photos = root / "empty_photos"
            empty_photos.mkdir()

            rc_init, _, err_init = run_cli_quiet([
                "init", "2026-08_stage-guards", "--config", str(cfg_path), "--source-folder", str(empty_photos),
            ])
            self.assertEqual(rc_init, 0, err_init)
            tdir = root / "trips" / "2026-08_stage-guards"
            shutil.rmtree(tdir / "output")

            # F-11a: 0-anchor synth must not create custom --out-dir
            custom_synth = root / "custom_synth_out"
            rc_s0, _, _ = run_cli_quiet([
                "synth", "--config", str(cfg_path), "--out-dir", str(custom_synth), "--offline",
            ])
            self.assertEqual(rc_s0, 0)
            self.assertFalse(custom_synth.exists())

            # Seed 1 photo + 1 authentic watch GPX so synth skips all days (written == 0)
            make_geotagged_jpg(empty_photos / "IMG_01.jpg", "2026:08:10 09:00:00", 36.06, -112.14, tz_offset="+00:00")
            write_synthetic_gpx(
                tdir / "gpx" / "garmin-20260810-watch.gpx",
                datetime(2026, 8, 10, 8, 45, tzinfo=timezone.utc),
                [(36.06, -112.14, 2000.0), (36.07, -112.13, 2050.0)],
                creator="Garmin Connect",
            )

            # F-11b: 0-written synth skip must not create output/_resolved_config.yml
            rc_s1, _, _ = run_cli_quiet(["synth", "--config", str(cfg_path), "--offline"])
            self.assertEqual(rc_s1, 0)
            self.assertFalse((tdir / "output" / "_resolved_config.yml").exists())

            # F-06a: Read-only cairn check (without --out) must not create output/ or _resolved_config.yml
            rc_chk, out_chk, _ = run_cli_quiet(["check", "--config", str(cfg_path)])
            self.assertEqual(rc_chk, 0)
            self.assertIn("2026-08-10", out_chk)
            self.assertFalse((tdir / "output").exists())

            # F-10: cairn sync-splits before cairn units writes 0 phantom manifests and accepts --photos-dir/--gpx-dir
            rc_ss0, out_ss0, err_ss0 = run_cli_quiet([
                "sync-splits", "--config", str(cfg_path),
                "--photos-dir", str(empty_photos), "--gpx-dir", str(tdir / "gpx"),
            ])
            self.assertEqual(rc_ss0, 0, err_ss0)
            self.assertIn("No exported story-unit folders found", out_ss0)
            self.assertFalse((tdir / "output" / "2026-08-10" / "_review" / "manifest.md").exists())

            # F-06b: cairn bundle into output/_bundles/ writes output/_resolved_config.yml with command == 'bundle'
            (tdir / "descriptions" / "Day01_01_description.md").write_text(
                "---\nunit: Day01_01\ntitle: Ridge\n---\n## Story\nGranite.\n## Media\n- `IMG_01.jpg`: Cairn.\n",
                encoding="utf-8",
            )
            rc_b, _, err_b = run_cli_quiet(["bundle", "--config", str(cfg_path)])
            self.assertEqual(rc_b, 0, err_b)
            receipt = tdir / "output" / "_resolved_config.yml"
            self.assertTrue(receipt.is_file())
            self.assertEqual(load_yaml_file(receipt)["_lock_meta"]["command"], "bundle")

    def test_unit_selector_validation_dry_run_prefix_symmetry_and_locked_status_isolation(self) -> None:
        """Verify unknown --unit fails with exit 2, all 5 --dry-run commands emit [DRY RUN], and locked status hides sqlite."""
        from cairn_log.config import save_trip_lock
        from cairn_log.core.biometrics import analyze_trip_biometrics
        from cairn_log.core.telemetry_db import TelemetryDB
        from cairn_log.core.weather import analyze_trip_weather
        from cairn_log.domain.telemetry_models import BioStepRow, DeviceRecord, WeatherRow, iso_to_utc_ms

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "config.yml"
            shutil.copy2(REPO_ROOT / "config.yml", cfg_path)
            photos = root / "photos"
            make_geotagged_jpg(photos / "IMG_01.jpg", "2026:08-10".replace("-", ":") + " 09:00:00", 36.06, -112.14, tz_offset="+00:00")
            make_geotagged_jpg(photos / "IMG_02.jpg", "2026:08:11 09:00:00", 36.07, -112.13, tz_offset="+00:00")

            rc_init, _, _ = run_cli_quiet([
                "init", "2026-08_unit-dry-status", "--config", str(cfg_path), "--source-folder", str(photos),
            ])
            self.assertEqual(rc_init, 0)
            tdir = root / "trips" / "2026-08_unit-dry-status"
            for d_str in ("2026-08-10", "2026-08-11"):
                write_synthetic_gpx(
                    tdir / "gpx" / f"{d_str}.gpx",
                    datetime.fromisoformat(f"{d_str}T08:45:00+00:00"),
                    [(36.06, -112.14, 2000.0), (36.07, -112.13, 2050.0)],
                )

            rc_u, _, err_u = run_cli_quiet(["units", "--config", str(cfg_path), "--no-sheets"])
            self.assertEqual(rc_u, 0, err_u)

            # F-07: Unknown --unit exits 2 on both maps and tag without creating empty _maps/ directories
            for cmd_argv in (
                ["maps", "--config", str(cfg_path), "--offline", "--unit", "Day99_99"],
                ["tag", "--config", str(cfg_path), "--validate-only", "--unit", "Day99_99"],
            ):
                rc_bad_u, _, err_bad_u = run_cli_quiet(cmd_argv)
                self.assertEqual(rc_bad_u, 2, cmd_argv[0])
                self.assertIn("Unknown unit selector 'Day99_99'", err_bad_u)
                self.assertIn("Day01_01", err_bad_u)
            self.assertFalse((tdir / "output" / "2026-08-10" / "_maps").exists())
            self.assertFalse((tdir / "output" / "2026-08-11" / "_maps").exists())

            # Valid single-unit map render creates _maps/ ONLY on Day 1, leaving Day 2 clean
            rc_m1, _, err_m1 = run_cli_quiet(["maps", "--config", str(cfg_path), "--offline", "--unit", "Day01_01"])
            self.assertEqual(rc_m1, 0, err_m1)
            self.assertTrue((tdir / "output" / "2026-08-10" / "_maps" / "Day01_01_map.jpg").is_file())
            self.assertFalse((tdir / "output" / "2026-08-11" / "_maps").exists())

            # F-09: All 5 --dry-run commands leave disk byte-identical and emit '[DRY RUN]'
            govee_csv = root / "thermo_hygro_a.csv"
            govee_csv.write_text(
                "Timestamp for sample frequency every 1 min,Temperature_Fahrenheit,Relative_Humidity\n"
                "2026-08-10 09:00:00,66.0,38.0\n",
                encoding="utf-8",
            )
            (tdir / "descriptions" / "Day01_01_description.md").write_text(
                "---\nunit: Day01_01\ntitle: T1\n---\n## Story\nS1.\n## Media\n- `IMG_01.jpg`: C1.\n",
                encoding="utf-8",
            )
            (tdir / "descriptions" / "Day02_01_description.md").write_text(
                "---\nunit: Day02_01\ntitle: T2\n---\n## Story\nS2.\n## Media\n- `IMG_02.jpg`: C2.\n",
                encoding="utf-8",
            )
            bundle_in = root / "bundle_in.md"
            bundle_in.write_text(
                "<!-- BEGIN FILE: Day01_01_description.md -->\n"
                "---\nunit: Day01_01\ntitle: Updated\n---\n## Story\nS1.\n## Media\n- `IMG_01.jpg`: C1.\n"
                "<!-- END FILE: Day01_01_description.md -->\n",
                encoding="utf-8",
            )
            tile_cache = root / ".cache" / "tiles" / "10" / "1" / "1.png"
            tile_cache.parent.mkdir(parents=True)
            tile_cache.write_bytes(b"png")

            def _hash_tree(base: Path) -> dict[str, str]:
                """Return relative-path to SHA-256 mapping across all files under ``base``."""
                return {
                    p.relative_to(base).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in sorted(base.rglob("*"))
                    if p.is_file()
                }

            before_snap = _hash_tree(root)
            for dry_cmd in (
                ["ingest", str(govee_csv), "--config", str(cfg_path), "--dry-run"],
                ["archive", "--config", str(cfg_path), "--dry-run"],
                ["unbundle", "--source", str(bundle_in), "--config", str(cfg_path), "--dry-run"],
                ["tag", "--copy-review", "--config", str(cfg_path), "--dry-run"],
                ["clean-cache", "--all", "--config", str(cfg_path), "--dry-run"],
            ):
                rc_dry, out_dry, err_dry = run_cli_quiet(dry_cmd)
                self.assertEqual(rc_dry, 0, f"{dry_cmd[0]} failed: {err_dry}")
                self.assertIn("[DRY RUN]", out_dry, f"Missing [DRY RUN] on {dry_cmd[0]}: {out_dry}")
            self.assertEqual(_hash_tree(root), before_snap)

            # F-13: Populate workstation SQLite, lock trip without slices, verify status reports weather=none, biometrics=none
            db_path = root / "shared" / "telemetry.sqlite"
            ts_ms = iso_to_utc_ms("2026-08-10T09:00:00Z")
            with TelemetryDB(db_path, create=True) as db:
                db.register_device(DeviceRecord("a", "Sensor A", "weather"))
                db.upsert_weather_samples([WeatherRow("a", ts_ms, 68.0, 35.0)])
                db.register_device(DeviceRecord("garmin_watch", "Watch", "biometrics"))
                db.upsert_bio_steps([BioStepRow(ts_ms, ts_ms + 60_000, "garmin_watch", 110)])

            unlocked_cfg = load_config(cfg_path, trip="2026-08_unit-dry-status", require_trip=True)
            _, st_unlocked, _ = run_cli_quiet(["status", "--config", str(cfg_path), "--trip", "2026-08_unit-dry-status"])
            self.assertIn("weather=sqlite, biometrics=sqlite", st_unlocked)

            save_trip_lock(unlocked_cfg)
            locked_cfg = load_config(cfg_path, trip="2026-08_unit-dry-status", require_trip=True)
            self.assertIsNone(analyze_trip_weather(locked_cfg))
            self.assertIsNone(analyze_trip_biometrics(locked_cfg))
            _, st_locked, _ = run_cli_quiet(["status", "--config", str(cfg_path), "--trip", "2026-08_unit-dry-status"])
            self.assertIn("weather=none, biometrics=none", st_locked)
            self.assertIn("trip.lock=present", st_locked)

    def test_cli_tilde_expansion_pipeline_path_ratchet_and_gitignore_parity(self) -> None:
        """Verify CLI ~/... flags expand to user home across pipeline stages and .gitignore matches runtime paths."""
        from cairn_log.config import DEFAULT_CONFIG
        from cairn_log.core.telemetry_db import TelemetryDB
        from cairn_log.domain.telemetry_models import BioStepRow, DeviceRecord, WeatherRow, iso_to_utc_ms

        # F-08 AST ratchet: zero bare Path(...).resolve() calls (without expanduser / resolve_cli_path) in pipeline/*.py
        for pipe_py in sorted((REPO_ROOT / "src" / "cairn_log" / "pipeline").glob("*.py")):
            rel = pipe_py.relative_to(REPO_ROOT).as_posix()
            tree = ast.parse(pipe_py.read_text(encoding="utf-8"), filename=rel)
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "resolve"
                    and isinstance(node.func.value, ast.Call)
                    and isinstance(node.func.value.func, ast.Name)
                    and node.func.value.func.id == "Path"
                ):
                    self.fail(f"{rel}:{node.lineno} calls Path(...).resolve() without expanduser()/resolve_cli_path()")

        # F-08 Behavioral check across bundle, weather, biometrics, excel, journal, and ingest
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "fake_user_home"
            fake_home.mkdir()
            work_cwd = root / "work_cwd"
            work_cwd.mkdir()

            cfg_path = root / "config.yml"
            shutil.copy2(REPO_ROOT / "config.yml", cfg_path)
            photos = fake_home / "cam_photos"
            make_geotagged_jpg(photos / "IMG_01.jpg", "2026:08:10 09:00:00", 36.06, -112.14, tz_offset="+00:00")

            govee_home = fake_home / "thermo_hygro_a.csv"
            govee_home.write_text(
                "Timestamp for sample frequency every 1 min,Temperature_Fahrenheit,Relative_Humidity\n"
                "2026-08-10 09:00:00,66.0,38.0\n",
                encoding="utf-8",
            )

            ts_ms = iso_to_utc_ms("2026-08-10T09:00:00Z")
            old_cwd = Path.cwd()
            try:
                os.chdir(work_cwd)
                with patch.dict(os.environ, {"HOME": str(fake_home), "USERPROFILE": str(fake_home)}):
                    rc_init, _, err_init = run_cli_quiet([
                        "init", "2026-08_tilde", "--config", str(cfg_path), "--source-folder", "~/cam_photos",
                    ])
                    self.assertEqual(rc_init, 0, err_init)
                    tdir = root / "trips" / "2026-08_tilde"
                    write_synthetic_gpx(
                        tdir / "gpx" / "2026-08-10.gpx",
                        datetime(2026, 8, 10, 8, 45, tzinfo=timezone.utc),
                        [(36.06, -112.14, 2000.0), (36.07, -112.13, 2050.0)],
                    )
                    with TelemetryDB(root / "shared" / "telemetry.sqlite", create=True) as db:
                        db.register_device(DeviceRecord("a", "Sensor A", "weather"))
                        db.upsert_weather_samples([WeatherRow("a", ts_ms, 67.0, 42.0)])
                        db.register_device(DeviceRecord("garmin_watch", "Watch", "biometrics"))
                        db.upsert_bio_steps([BioStepRow(ts_ms, ts_ms + 60_000, "garmin_watch", 120)])

                    (tdir / "descriptions" / "Day01_01_description.md").write_text(
                        "---\nunit: Day01_01\ntitle: T\n---\n## Story\nS.\n## Media\n- `IMG_01.jpg`: C.\n",
                        encoding="utf-8",
                    )

                    for argv in (
                        ["ingest", "~/thermo_hygro_a.csv", "--config", str(cfg_path), "--dry-run"],
                        ["bundle", "--config", str(cfg_path), "--out", "~/out_bundle.md"],
                        ["weather", "--config", str(cfg_path), "--no-chart", "--out", "~/wx.md", "--csv-out", "~/wx.csv"],
                        ["biometrics", "--config", str(cfg_path), "--no-chart", "--out", "~/bio.md", "--csv-out", "~/bio.csv"],
                        ["excel", "--config", str(cfg_path), "--out", "~/tracks.xlsx"],
                        ["units", "--config", str(cfg_path), "--no-sheets"],
                        ["journal", "--config", str(cfg_path), "--media-mode", "link-local", "--out-dir", "~/journal_out"],
                    ):
                        rc_cmd, _, err_cmd = run_cli_quiet(argv)
                        self.assertEqual(rc_cmd, 0, f"{argv[0]} failed: {err_cmd}")
            finally:
                os.chdir(old_cwd)

            self.assertFalse((work_cwd / "~").exists())
            for expected_rel in ("out_bundle.md", "wx.md", "wx.csv", "bio.md", "bio.csv", "tracks.xlsx", "journal_out/index.html"):
                self.assertTrue((fake_home / expected_rel).is_file(), f"Missing ~/ expanded output: {expected_rel}")

        # F-14: .gitignore runtime-path parity against DEFAULT_CONFIG and absence of vestigial root rules
        gi_rules = {
            ln.strip()
            for ln in (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        }
        expected_root_ignores = {
            f"/{DEFAULT_CONFIG['paths']['trips_dir'].strip('/')}/",
            f"/{DEFAULT_CONFIG['paths']['shared_dir'].strip('/')}/",
            f"/{Path(DEFAULT_CONFIG['paths']['credentials_path']).parts[0]}/",
            f"/{Path(DEFAULT_CONFIG['maps']['tile_cache_dir']).parts[0]}/",
            "*.sqlite*",
        }
        self.assertTrue(expected_root_ignores.issubset(gi_rules))
        self.assertNotIn("/data/", gi_rules)
        self.assertNotIn("/output/", gi_rules)


    def test_google_drive_expired_refresh_token_falls_back_to_interactive_oauth(self) -> None:
        """Verify expired/revoked OAuth refresh tokens trigger InstalledAppFlow re-auth instead of crashing."""
        import types
        from unittest.mock import MagicMock, patch
        from cairn_log.services.google_drive import upload_workbook_to_google_sheet

        class FakeRefreshError(Exception):
            """Stub google.auth.exceptions.RefreshError."""

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            xlsx_p = root / "gpx_tracks.xlsx"
            cred_p = root / "credentials.json"
            tok_p = root / "token.json"
            xlsx_p.write_bytes(b"PK")
            cred_p.write_text('{"installed":{}}', encoding="utf-8")
            tok_p.write_text('{"refresh_token":"revoked"}', encoding="utf-8")

            stale_creds = MagicMock(valid=False, expired=True, refresh_token="revoked")
            stale_creds.refresh.side_effect = FakeRefreshError("invalid_grant: Token has been expired or revoked.")
            fresh_creds = MagicMock(valid=True)
            fresh_creds.to_json.return_value = '{"token":"fresh_access_token"}'

            fake_flow_cls = MagicMock()
            fake_flow_cls.from_client_secrets_file.return_value.run_local_server.return_value = fresh_creds

            fake_svc = MagicMock()
            fake_svc.files.return_value.list.return_value.execute.return_value = {"files": []}
            fake_svc.files.return_value.create.return_value.execute.return_value = {
                "id": "sheet_123",
                "webViewLink": "https://docs.google.com/spreadsheets/d/sheet_123",
            }
            fake_creds_cls = MagicMock(from_authorized_user_file=MagicMock(return_value=stale_creds))
            fake_build = MagicMock(return_value=fake_svc)

            fake_mods = {
                "google": types.ModuleType("google"),
                "google.auth": types.ModuleType("google.auth"),
                "google.auth.exceptions": types.SimpleNamespace(RefreshError=FakeRefreshError),
                "google.auth.transport": types.ModuleType("google.auth.transport"),
                "google.auth.transport.requests": types.SimpleNamespace(Request=MagicMock()),
                "google.oauth2": types.ModuleType("google.oauth2"),
                "google.oauth2.credentials": types.SimpleNamespace(Credentials=fake_creds_cls),
                "google_auth_oauthlib": types.ModuleType("google_auth_oauthlib"),
                "google_auth_oauthlib.flow": types.SimpleNamespace(InstalledAppFlow=fake_flow_cls),
                "googleapiclient": types.ModuleType("googleapiclient"),
                "googleapiclient.discovery": types.SimpleNamespace(build=fake_build),
                "googleapiclient.http": types.SimpleNamespace(MediaFileUpload=MagicMock()),
            }
            with patch.dict("sys.modules", fake_mods):
                fid, url = upload_workbook_to_google_sheet(
                    xlsx_p,
                    sheet_title="Chiricahua 2026 GPX Tracks",
                    credentials_path=cred_p,
                    token_path=tok_p,
                )

            self.assertEqual(fid, "sheet_123")
            self.assertIn("sheet_123", url)
            stale_creds.refresh.assert_called_once()
            fake_flow_cls.from_client_secrets_file.assert_called_once()
            fake_build.assert_called_once_with("drive", "v3", credentials=fresh_creds)
            self.assertEqual(tok_p.read_text(encoding="utf-8"), '{"token":"fresh_access_token"}')


    def test_nullable_float_config_fields_and_synth_timeline_clip_to_photos_min(self) -> None:
        """Verify float | None config fields stay floats (not strings) and cairn synth clips Timeline points cleanly."""
        import json

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "config.yml"
            shutil.copy2(REPO_ROOT / "config.yml", cfg_path)
            photos = root / "photos"
            make_geotagged_jpg(photos / "20260815_100000.jpg", "2026:08:15 10:00:00", 37.2300, -108.4618, tz_offset="-06:00")
            make_geotagged_jpg(photos / "20260815_103000.jpg", "2026:08:15 10:30:00", 37.2350, -108.4650, tz_offset="-06:00")

            rc_init, _, err_init = run_cli_quiet([
                "init", "2026-08-15-clip-test", "--config", str(cfg_path),
                "--timezone", "America/Denver", "--source-folder", str(photos),
            ])
            self.assertEqual(rc_init, 0, err_init)

            tdir = root / "trips" / "2026-08-15-clip-test"
            (tdir / "trip.yml").write_text(
                'trip:\n  timezone: "America/Denver"\n  fallback_utc_offset_hours: -6\n  timezone_label: "MDT"\n'
                "photo_gpx:\n  timeline_clip_to_photos_min: 15\n"
                "weather:\n  calibration_temp_offset_f: 0.45\n  calibration_rh_offset_pct: -1.25\n",
                encoding="utf-8",
            )
            tl_payload = {
                "semanticSegments": [
                    {
                        "startTime": "2026-08-15T13:00:00Z",
                        "endTime": "2026-08-15T19:00:00Z",
                        "timelinePath": [
                            {"point": "37.1000°, -108.3000°", "time": "2026-08-15T14:00:00Z"},
                            {"point": "37.2325°, -108.4630°", "time": "2026-08-15T16:15:00Z"},
                            {"point": "37.5000°, -108.9000°", "time": "2026-08-15T18:30:00Z"},
                        ],
                    }
                ]
            }
            (root / "shared" / "Timeline.json").write_text(json.dumps(tl_payload), encoding="utf-8")

            cfg = load_config(cfg_path, trip="2026-08-15-clip-test", require_trip=True)
            self.assertIsInstance(cfg.photo_gpx.timeline_clip_to_photos_min, float)
            self.assertEqual(cfg.photo_gpx.timeline_clip_to_photos_min, 15.0)
            self.assertIsInstance(cfg.weather.calibration_temp_offset_f, float)
            self.assertEqual(cfg.weather.calibration_temp_offset_f, 0.45)
            self.assertIsInstance(cfg.weather.calibration_rh_offset_pct, float)
            self.assertEqual(cfg.weather.calibration_rh_offset_pct, -1.25)

            rc_syn, out_syn, err_syn = run_cli_quiet([
                "synth", "--config", str(cfg_path), "--trip", "2026-08-15-clip-test", "--all", "--offline",
            ])
            self.assertEqual(rc_syn, 0, err_syn)
            self.assertIn("synth-20260815-synthesized-route.gpx", out_syn)
            gpx_out = tdir / "gpx" / "synth-20260815-synthesized-route.gpx"
            self.assertTrue(gpx_out.is_file())
            gpx_xml = gpx_out.read_text(encoding="utf-8")
            self.assertIn("37.2325", gpx_xml)
            self.assertNotIn("37.5", gpx_xml)


if __name__ == "__main__":
    unittest.main()
