"""
cairn-log :: Layer Isolation, Config Lockfile, Timezone & EXIF Regression Tests
===============================================================================

Verifies foundational layer-isolation invariants across domain primitives,
configuration resolution, media EXIF extraction, and global CLI boundaries:
  1. Monotonic spring-forward DST localization on naive photo EXIF and filename
     timestamps (``localize_monotonic``).
  2. Strict YAML scalar coercion (rejecting booleans on numeric fields, non-finite
     floats, and container types) with clean CLI error exit codes.
  3. Global ``cairn status`` and ``cairn ingest`` workspace isolation when a sole
     trip workspace exists under ``trips/`` without ``--trip``.
  4. Portable ``trip.lock.yml`` reload preservation of safe trip-relative
     ``PathsConfig`` subpaths and recursive pruning of nested unknown keys.
  5. Non-editable ``site-packages`` installation fallback anchoring runtime
     directories to the working directory when ``./config.yml`` is absent.
  6. Single-pass EXIF ``GPSImgDirection`` extraction and on-demand ``pillow_heif``
     opener registration without import-time side effects.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import types
import ast
import openpyxl
import unittest
import hashlib
import numpy as np
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from PIL import Image

from tests.helpers import (
    REPO_ROOT,
    ensure_gpxpy_available,
    make_geotagged_jpg,
    run_cli_quiet,
    write_synthetic_gpx,
)

from cairn_log.config import load_config, save_trip_lock
from cairn_log.core.descriptions import parse_description_file
from cairn_log.core.media_io import extract_media_item
from cairn_log.core.pack_state import load_fuel_log_model
from cairn_log.core.summaries import parse_trip_summary_file
from cairn_log.adapters.google_timeline import load_google_timeline
from cairn_log.core.trip_plan import build_trip_plan, prepare_unit_for_mapping
from cairn_log.domain.geo import compute_framed_mercator_bounds
from cairn_log.domain.time_windows import TravelTzWindow, localize_monotonic, tz_for_naive
from cairn_log.core.telemetry_db import TelemetryDB
from cairn_log.domain.telemetry_models import (
    BioStepRow, TimelineActivity, TimelinePoint, TimelineVisit, WeatherRow, dt_to_utc_ms,
)
from cairn_log.domain.yaml_io import (
    load_yaml_file,
    coerce_yaml_bool,
    coerce_yaml_finite_float,
    coerce_yaml_int,
)
from cairn_log.services.dem import bilinear_sample_dem_m, fetch_cached_dem_grid
from cairn_log.services.exiftool import build_exiftool_record, run_exiftool_batch, verify_exiftool_readback
from cairn_log.services.google_drive import upload_workbook_to_google_sheet
from cairn_log.services.elevation import TrackPointRec, enrich_track_elevations
from cairn_log.services.tiles import fetch_basemap_image, resolve_basemap_preset

ensure_gpxpy_available()


class TestLayerIsolationFoundations(unittest.TestCase):
    """Domain-level regression tests for foundational layer boundaries and config isolation."""

    def test_spring_forward_media_localization_monotonicity_and_tz_lookup(self) -> None:
        """Verify naive EXIF and filename timestamps stay monotonic across spring-forward DST gaps."""
        denver = ZoneInfo("America/Denver")
        win = TravelTzWindow(
            start_naive=datetime(2026, 8, 10, 0, 0),
            end_naive=datetime(2026, 8, 12, 23, 59),
            tz=denver,
            tz_name="America/Denver",
        )
        self.assertEqual(tz_for_naive(datetime(2026, 8, 11, 12, 0), timezone.utc, [win]), denver)
        self.assertEqual(tz_for_naive(datetime(2026, 8, 15, 12, 0), timezone.utc, [win]), timezone.utc)

        clamped = localize_monotonic(datetime(2026, 3, 8, 2, 30), denver).astimezone(timezone.utc)
        self.assertEqual(clamped, datetime(2026, 3, 8, 9, 0, tzinfo=timezone.utc))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy2(REPO_ROOT / "config.yml", root / "config.yml")
            tdir = root / "trips" / "2026-03-08_spring"
            tdir.mkdir(parents=True)
            (tdir / "trip.yml").write_text('trip:\n  timezone: "America/Denver"\n', encoding="utf-8")
            cfg = load_config(root / "config.yml", trip="2026-03-08_spring", require_trip=True)

            # 1) Filename-derived naive timestamps across 01:50 -> 02:15 -> 02:45 -> 03:10
            fn_names = [
                "IMG_20260308_015000.jpg",
                "IMG_20260308_021500.jpg",
                "IMG_20260308_024500.jpg",
                "IMG_20260308_031000.jpg",
            ]
            fn_utcs: list[datetime] = []
            for fname in fn_names:
                fpath = root / fname
                Image.new("RGB", (12, 12)).save(fpath, format="JPEG")
                extracted = extract_media_item(fpath, "photos", cfg)
                self.assertIsNotNone(extracted)
                assert extracted is not None
                fn_utcs.append(extracted["time_utc"])

            self.assertEqual(fn_utcs, sorted(fn_utcs))
            self.assertEqual(fn_utcs[0], datetime(2026, 3, 8, 8, 50, tzinfo=timezone.utc))
            self.assertEqual(fn_utcs[1], datetime(2026, 3, 8, 9, 0, tzinfo=timezone.utc))
            self.assertEqual(fn_utcs[2], datetime(2026, 3, 8, 9, 0, tzinfo=timezone.utc))
            self.assertEqual(fn_utcs[3], datetime(2026, 3, 8, 9, 10, tzinfo=timezone.utc))

            # 2) Naive EXIF DateTimeOriginal without OffsetTimeOriginal vs. explicit -07:00 offset
            exif_naive_p = root / "exif_gap_naive.jpg"
            im = Image.new("RGB", (12, 12))
            ex = Image.Exif()
            ex[0x8769] = {36867: "2026:03:08 02:30:00"}
            im.save(exif_naive_p, format="JPEG", exif=ex)
            it_naive = extract_media_item(exif_naive_p, "photos", cfg)
            assert it_naive is not None
            self.assertEqual(it_naive["time_utc"], datetime(2026, 3, 8, 9, 0, tzinfo=timezone.utc))

            exif_fixed_p = make_geotagged_jpg(
                root / "exif_gap_fixed.jpg",
                "2026:03:08 02:30:00",
                36.1,
                -112.1,
                tz_offset="-07:00",
            )
            it_fixed = extract_media_item(exif_fixed_p, "photos", cfg)
            assert it_fixed is not None
            self.assertEqual(it_fixed["time_utc"], datetime(2026, 3, 8, 9, 30, tzinfo=timezone.utc))

    def test_strict_yaml_scalar_coercions_and_cli_error_boundary(self) -> None:
        """Verify strict scalar coercers, frontmatter integer guards, fuel intake parity, and CLI exit 2."""
        self.assertTrue(coerce_yaml_bool("yes", "flag"))
        self.assertFalse(coerce_yaml_bool(0, "flag"))
        self.assertTrue(coerce_yaml_bool(None, "flag", default=True))
        self.assertEqual(coerce_yaml_int("42", "cnt"), 42)
        self.assertEqual(coerce_yaml_int(12.0, "cnt"), 12)
        self.assertAlmostEqual(coerce_yaml_finite_float("3.5", "val"), 3.5)

        for bad_bool in (2, "maybe", [True]):
            with self.assertRaises(ValueError):
                coerce_yaml_bool(bad_bool, "flag")
        for bad_int in (True, False, 3.25, float("inf"), float("nan"), "12.5", [3], {"a": 1}):
            with self.assertRaises(ValueError):
                coerce_yaml_int(bad_int, "cnt")
        for bad_float in (True, float("inf"), float("-inf"), float("nan"), "abc", [1.0], {"k": 2.0}):
            with self.assertRaises(ValueError):
                coerce_yaml_finite_float(bad_float, "num")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_txt = (REPO_ROOT / "config.yml").read_text(encoding="utf-8")

            for snippet in (
                "\ntelemetry:\n  ele_smooth_window: .inf\n",
                "\ntelemetry:\n  ele_smooth_window: [5]\n",
                "\ntelemetry:\n  moving_speed_min_mph: [1, 2]\n",
            ):
                bad_cfg = root / "bad_config.yml"
                bad_cfg.write_text(base_txt + snippet, encoding="utf-8")
                code, _, err = run_cli_quiet(["status", "--config", str(bad_cfg)])
                self.assertEqual(code, 2, err)
                self.assertIn("cairn status: error:", err)
                self.assertNotIn("Traceback", err)

            for bad_exp in ("true", "[3]", "3.5"):
                md_p = root / "Day01_01_description.md"
                md_p.write_text(
                    f"---\nunit: Day01_01\nexpected_count: {bad_exp}\n---\n## Story\nProse.\n",
                    encoding="utf-8",
                )
                with self.assertRaises(ValueError):
                    parse_description_file(md_p)

            for bad_days in ("false", "[2]", "two"):
                ts_p = root / "trip_summary.md"
                ts_p.write_text(
                    f"---\ntitle: Trek\ndays: {bad_days}\n---\n## Intro\nHello.\n",
                    encoding="utf-8",
                )
                with self.assertRaises(ValueError):
                    parse_trip_summary_file(ts_p)

            # Verify unified _build_intake_event preserves both catalog overrides and custom qty scaling
            shutil.copy2(REPO_ROOT / "config.yml", root / "config.yml")
            tdir = root / "trips" / "2026-08_fuel-parity"
            tdir.mkdir(parents=True)
            (tdir / "trip.yml").write_text('trip:\n  timezone: "UTC"\n', encoding="utf-8")
            (tdir / "fuel_log.yml").write_text(
                'items:\n  bar:\n    label: "Bar"\n    gross_g: 50.0\n    net_g: 45.0\n    kcal: 200\n'
                'days:\n  "2026-08-10":\n    intake:\n'
                '      - item: "bar"\n        qty: 2.0\n        kcal: 410\n'
                '      - label: "Trail Mix"\n        qty: 1.5\n        gross_g: 100.0\n        net_g: 96.0\n        kcal: 500\n',
                encoding="utf-8",
            )
            f_cfg = load_config(root / "config.yml", trip="2026-08_fuel-parity", require_trip=True)
            f_mod = load_fuel_log_model(f_cfg)
            assert f_mod is not None
            ev_cat, ev_cus = f_mod.days["2026-08-10"].intake
            self.assertEqual((ev_cat.gross_g, ev_cat.net_g, ev_cat.kcal), (100.0, 90.0, 410.0))
            self.assertEqual((ev_cus.gross_g, ev_cus.net_g, ev_cus.kcal), (150.0, 144.0, 750.0))

    def test_global_status_and_ingest_do_not_autobind_sole_trip(self) -> None:
        """Verify global status survives 1 broken trip and global ingest ignores unrelated sole trip TZ."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy2(REPO_ROOT / "config.yml", root / "config.yml")
            (root / "shared").mkdir()
            (root / "shared" / "user.yml").write_text('trip:\n  timezone: "UTC"\n', encoding="utf-8")

            sole_broken = root / "trips" / "2026-09_sole-broken"
            sole_broken.mkdir(parents=True)
            (sole_broken / "trip.yml").write_text('maps:\n  contour_mode: "invalid_mode"\n', encoding="utf-8")

            st_code, st_out, st_err = run_cli_quiet(["status", "--config", str(root / "config.yml")])
            self.assertEqual(st_code, 0, st_err)
            self.assertIn("SQLite Store", st_out)
            self.assertIn("2026-09_sole-broken [CONFIG ERROR:", st_out)

            st_exp_c, _, st_exp_e = run_cli_quiet([
                "status", "--config", str(root / "config.yml"), "--trip", "2026-09_sole-broken",
            ])
            self.assertEqual(st_exp_c, 2)
            self.assertIn("Invalid value", st_exp_e)

            shutil.rmtree(sole_broken)
            tokyo_trip = root / "trips" / "2026-05_tokyo-walk"
            tokyo_trip.mkdir(parents=True)
            (tokyo_trip / "trip.yml").write_text('trip:\n  timezone: "Asia/Tokyo"\n', encoding="utf-8")

            fit_p = root / "hike.fit"
            fit_p.write_bytes(b"\x0e\x10\x00\x00\x00\x00\x00\x00.FIT\x00\x00")
            t0 = datetime(2026, 8, 10, 18, 0, tzinfo=timezone.utc)
            t1 = datetime(2026, 8, 10, 18, 30, tzinfo=timezone.utc)
            fake_msgs = {
                "session_mesgs": [{"start_time": t0, "timestamp": t1, "sport": "hiking"}],
                "record_mesgs": [
                    {"timestamp": t0, "lat": 36.1, "lon": -112.1, "enhanced_altitude": 2000.0},
                    {"timestamp": t1, "lat": 36.11, "lon": -112.11, "enhanced_altitude": 2050.0},
                ],
            }
            fake_sdk = types.ModuleType("garmin_fit_sdk")
            fake_sdk.Stream = types.SimpleNamespace(from_file=lambda _p: object())  # type: ignore[attr-defined]
            fake_sdk.Decoder = lambda _s: types.SimpleNamespace(read=lambda: (fake_msgs, []))  # type: ignore[attr-defined]

            gpx_global = root / "gpx_global"
            gpx_trip = root / "gpx_tokyo"
            with patch.dict("sys.modules", {"garmin_fit_sdk": fake_sdk}):
                c_g, _, e_g = run_cli_quiet([
                    "ingest", "--config", str(root / "config.yml"),
                    "--export-gpx-dir", str(gpx_global), "--force", str(fit_p),
                ])
                self.assertEqual(c_g, 0, e_g)
                c_t, _, e_t = run_cli_quiet([
                    "ingest", "--config", str(root / "config.yml"), "--trip", "2026-05_tokyo-walk",
                    "--export-gpx-dir", str(gpx_trip), "--force", str(fit_p),
                ])
                self.assertEqual(c_t, 0, e_t)

            self.assertTrue((gpx_global / "garmin-20260810-hiking.gpx").is_file())
            self.assertTrue((gpx_trip / "garmin-20260811-hiking.gpx").is_file())

    def test_portable_trip_lock_preserves_custom_subpaths_and_prunes_nested_keys(self) -> None:
        """Verify standalone trip.lock.yml preserves trip-relative paths, strips host escapes, and prunes nested keys."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy2(REPO_ROOT / "config.yml", root / "config.yml")
            (root / "shared").mkdir()
            host_exif = (root / "host2_bin" / "exiftool").resolve()

            tdir = root / "trips" / "2026-08_custom-layout"
            (tdir / "custom_tracks").mkdir(parents=True)
            (tdir / "custom_desc").mkdir(parents=True)
            trip_yml = tdir / "trip.yml"
            trip_yml.write_text(
                'trip:\n  timezone: "America/Denver"\n'
                'paths:\n  gpx_dir: "custom_tracks"\n  descriptions_dir: "custom_desc"\n',
                encoding="utf-8",
            )
            cfg1 = load_config(root / "config.yml", trip="2026-08_custom-layout", require_trip=True)
            lock_p = save_trip_lock(cfg1, "archive")

            # Remove gitignored trip.yml and simulate opening on a second host with nested stale keys & unsafe path escape
            trip_yml.unlink()
            (root / "shared" / "user.yml").write_text(
                f'paths:\n  exiftool_path: "{host_exif.as_posix()}"\n',
                encoding="utf-8",
            )
            augmented_lock = (
                lock_p.read_text(encoding="utf-8")
                + "\nbiometrics:\n  libreview:\n    obsolete_future_key: 99\n"
                + "weather:\n  sensors:\n    - id: a\n      file: thermo_hygro_a.csv\n      obsolete_sensor_key: 1\n"
            ).replace("output_dir: output", 'output_dir: "../outside_escape"\n  exiftool_path: "/foreign/exiftool"')
            lock_p.write_text(augmented_lock, encoding="utf-8")

            reloaded = load_config(root / "config.yml", trip="2026-08_custom-layout", require_trip=True)
            self.assertEqual(reloaded.paths.gpx_dir, tdir.resolve() / "custom_tracks")
            self.assertEqual(reloaded.paths.descriptions_dir, tdir.resolve() / "custom_desc")
            self.assertEqual(reloaded.paths.output_dir, tdir.resolve() / "output")
            self.assertEqual(reloaded.paths.exiftool_path, host_exif)
            self.assertEqual(reloaded.trip.timezone, "America/Denver")

            lock_p.write_text("- not_a_mapping\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_config(root / "config.yml", trip="2026-08_custom-layout", require_trip=True)

    def test_installed_package_cwd_fallback_without_source_config(self) -> None:
        """Verify non-editable site-packages install anchors shared/ and caches under CWD when config.yml is absent."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_site = root / "venv" / "lib" / "python3.11" / "site-packages"
            shutil.copytree(REPO_ROOT / "src" / "cairn_log", fake_site / "cairn_log")
            work_dir = root / "expedition_workspace"
            (work_dir / "my_trip" / "gpx").mkdir(parents=True)

            env = dict(os.environ)
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            env["PYTHONPATH"] = str(fake_site)
            probe = (
                "import json; from cairn_log.config import load_config; "
                "cfg = load_config(None, trip='my_trip', require_trip=True); "
                "print(json.dumps({'repo_root': str(cfg.repo_root), 'db': str(cfg.paths.shared_telemetry_db), "
                "'tiles': str(cfg.maps.tile_cache_dir)}))"
            )
            proc = subprocess.run(
                [sys.executable, "-B", "-c", probe],
                cwd=work_dir,
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=True,
            )
            parsed = json.loads(proc.stdout)
            self.assertEqual(Path(parsed["repo_root"]), work_dir.resolve())
            self.assertEqual(Path(parsed["db"]), (work_dir / "shared" / "telemetry.sqlite").resolve())
            self.assertEqual(Path(parsed["tiles"]), (work_dir / ".cache" / "tiles").resolve())

    def test_single_pass_exif_bearing_and_on_demand_heif_registration(self) -> None:
        """Verify master photos open once for EXIF+bearing and pillow_heif registers on demand without import side effects."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy2(REPO_ROOT / "config.yml", root / "config.yml")
            tdir = root / "trips" / "2026-08_single-exif"
            (tdir / "gpx").mkdir(parents=True)
            pdir = root / "photos"
            pdir.mkdir()
            (tdir / "trip.yml").write_text('trip:\n  timezone: "UTC"\n', encoding="utf-8")
            (tdir / "sources.yml").write_text(f'directories:\n  - "{pdir.as_posix()}"\n', encoding="utf-8")
            write_synthetic_gpx(
                tdir / "gpx" / "onx-20260810-hike.gpx",
                datetime(2026, 8, 10, 14, 0, tzinfo=timezone.utc),
                [(36.1, -112.1, 2000.0), (36.11, -112.11, 2050.0)],
            )
            make_geotagged_jpg(
                pdir / "IMG_01.jpg",
                "2026:08:10 14:05:00",
                36.105,
                -112.105,
                tz_offset="+00:00",
                bearing_deg=135.0,
            )
            cfg = load_config(root / "config.yml", trip="2026-08_single-exif", require_trip=True)

            open_calls = 0
            orig_open = Image.open

            def _counting_open(fp: object, *args: object, **kwargs: object) -> Image.Image:
                """Count Image.open invocations on IMG_01.jpg while delegating to Pillow."""
                nonlocal open_calls
                if Path(str(fp)).name == "IMG_01.jpg":
                    open_calls += 1
                return orig_open(fp, *args, **kwargs)  # type: ignore[arg-type]

            with patch("PIL.Image.open", side_effect=_counting_open):
                plans, _ = build_trip_plan(cfg)
                prep_u = prepare_unit_for_mapping(plans[0]["units"][0], "2026-08-10", None, cfg)

            self.assertEqual(open_calls, 1)
            bearings = prep_u["prepared_items"][0]["bearings"]
            self.assertEqual(len(bearings), 1)
            self.assertAlmostEqual(bearings[0].bearing_deg, 135.0, places=1)
            self.assertEqual(bearings[0].source, "exif")

            env = dict(os.environ)
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            env["PYTHONPATH"] = str(REPO_ROOT / "src")
            heif_probe = (
                "import json, pathlib, sys, types; calls = []; "
                "m = types.ModuleType('pillow_heif'); "
                "m.register_heif_opener = lambda: calls.append(1); "
                "sys.modules['pillow_heif'] = m; "
                "import cairn_log.core.media_io, cairn_log.core.bearings, cairn_log.renderers.contact_sheets; "
                "at_import = len(calls); "
                "cairn_log.core.bearings.extract_exif_bearing(pathlib.Path('nonexistent.heic')); "
                "cairn_log.core.media_io.ensure_heif_registered(); "
                "print(json.dumps({'at_import': at_import, 'after_use': len(calls)}))"
            )
            proc = subprocess.run(
                [sys.executable, "-B", "-c", heif_probe],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=True,
            )
            heif_counts = json.loads(proc.stdout)
            self.assertEqual(heif_counts["at_import"], 0)
            self.assertEqual(heif_counts["after_use"], 1)

    def test_day_selectors_isolation_telemetry_cli_flags_receipt_and_wide_exports(self) -> None:
        """Verify zero-PIL day_selectors, pure telemetry_slices, --day/--all overrides, and receipt preservation."""
        # 1. Verify telemetry_slices.py has zero TelemetryDB or GPX imports and core/* has < 620 LOC
        ts_src = (REPO_ROOT / "src" / "cairn_log" / "core" / "telemetry_slices.py").read_text(encoding="utf-8")
        self.assertNotIn("TelemetryDB", ts_src)
        self.assertNotIn("load_gpx_dir_resolved", ts_src)
        for mod_rel in (
            "src/cairn_log/core/weather.py",
            "src/cairn_log/core/biometrics.py",
            "src/cairn_log/core/energy.py",
        ):
            mod_text = (REPO_ROOT / mod_rel).read_text(encoding="utf-8")
            self.assertLess(len(mod_text.splitlines()), 620, mod_rel)
            mod_tree = ast.parse(mod_text)
            csv_imports = [
                n for n in ast.walk(mod_tree)
                if isinstance(n, ast.Import) and any(a.name == "csv" for a in n.names)
            ]
            self.assertEqual(csv_imports, [], f"Unexpected csv writer dependency remaining in {mod_rel}")

        # 2. Verify cairn_log.core.day_selectors imports cleanly in a subprocess with PIL blocked
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = dict(os.environ)
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            env["PYTHONPATH"] = str(REPO_ROOT / "src")
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-c",
                    "import sys; sys.modules['PIL'] = None; "
                    "from cairn_log.core.day_selectors import select_date_strings; print('OK')",
                ],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=True,
            )
            self.assertEqual(proc.stdout.strip(), "OK")

            # 3. Verify --day and --all override trip.default_days across weather, biometrics, energy, and excel
            shutil.copy2(REPO_ROOT / "config.yml", root / "config.yml")
            c_init, _, e_init = run_cli_quiet(["init", "2026-08_selector-parity", "--config", str(root / "config.yml")])
            self.assertEqual(c_init, 0, e_init)
            tdir = root / "trips" / "2026-08_selector-parity"

            for idx, d_str in enumerate(("2026-08-10", "2026-08-11")):
                write_synthetic_gpx(
                    tdir / "gpx" / f"onx-{d_str.replace('-', '')}-day{idx + 1}.gpx",
                    datetime(2026, 8, 10 + idx, 14, 0, tzinfo=timezone.utc),
                    [(36.1 + idx * 0.02, -112.1, 2000.0), (36.12 + idx * 0.02, -112.12, 2120.0)],
                    step_minutes=60.0,
                )

            # Pin trip.default_days to ["1"] ("2026-08-10")
            (tdir / "trip.yml").write_text(
                'trip:\n  timezone: "UTC"\n  default_days: ["1"]\n',
                encoding="utf-8",
            )
            (tdir / "fuel_log.yml").write_text(
                'pack:\n  base_weight_lb: 18.0\n  initial_water_l: 2.0\n'
                'days:\n  "2026-08-10":\n    intake:\n      - item: "trail_meal_pouch"\n        qty: 1.0\n'
                '  "2026-08-11":\n    intake:\n      - item: "energy_bar"\n        qty: 2.0\n',
                encoding="utf-8",
            )

            cfg_trip = load_config(root / "config.yml", trip="2026-08_selector-parity", require_trip=True)
            with TelemetryDB(cfg_trip.paths.shared_telemetry_db, create=True) as db:
                for idx in range(2):
                    t_ms = dt_to_utc_ms(datetime(2026, 8, 10 + idx, 14, 15, tzinfo=timezone.utc))
                    db.upsert_weather_samples([WeatherRow("a", t_ms, 62.0 + idx * 6.0, 38.0)])
                    db.upsert_bio_steps([BioStepRow(t_ms, t_ms + 1_800_000, "garmin_watch", 2100 + idx * 900)])

            # Default run honors default_days=["1"]; --day 2 selects 2026-08-11; --all selects both days
            wx_csv = root / "wx_wide.csv"
            c_wx2, _, e_wx2 = run_cli_quiet([
                "weather", "--config", str(root / "config.yml"), "--trip", "2026-08_selector-parity",
                "--day", "2", "--no-chart", "--csv-out", str(wx_csv), "--archive-slice",
            ])
            self.assertEqual(c_wx2, 0, e_wx2)
            wx_md = (tdir / "output" / "_weather_log.md").read_text(encoding="utf-8")
            self.assertIn("2026-08-11", wx_md)
            self.assertNotIn("2026-08-10", wx_md)
            self.assertIn("68.00", wx_csv.read_text(encoding="utf-8"))
            self.assertTrue((tdir / "weather" / "weather_samples.csv").is_file())

            bio_csv = root / "bio_wide.csv"
            c_bio_all, _, e_bio_all = run_cli_quiet([
                "biometrics", "--config", str(root / "config.yml"), "--trip", "2026-08_selector-parity",
                "--all", "--no-chart", "--csv-out", str(bio_csv), "--freq", "30min",
            ])
            self.assertEqual(c_bio_all, 0, e_bio_all)
            bio_md = (tdir / "output" / "_biometrics_log.md").read_text(encoding="utf-8")
            self.assertIn("2026-08-10", bio_md)
            self.assertIn("2026-08-11", bio_md)
            self.assertIn("5,100", bio_md)

            en_csv = root / "en_wide.csv"
            c_en_all, _, e_en_all = run_cli_quiet([
                "energy", "--config", str(root / "config.yml"), "--trip", "2026-08_selector-parity",
                "--all", "--no-chart", "--csv-out", str(en_csv),
            ])
            self.assertEqual(c_en_all, 0, e_en_all)
            en_md = (tdir / "output" / "_energy_log.md").read_text(encoding="utf-8")
            # 650 kcal (Day 1 pouch) + 520 kcal (Day 2 2x260 bar) = 1,170 kcal total intake
            self.assertIn("1,170 kcal", en_md)
            self.assertGreaterEqual(len(en_csv.read_text(encoding="utf-8").splitlines()), 48)

            # Verify counterfactual scenario and sweep do NOT clobber output/_resolved_config.yml
            rc_path = tdir / "output" / "_resolved_config.yml"
            self.assertEqual(load_yaml_file(rc_path)["_lock_meta"]["command"], "energy")

            c_sw, _, e_sw = run_cli_quiet([
                "energy", "sweep", "--no-chart", "--param", "pack_delta_lb=-2:2:2",
                "--config", str(root / "config.yml"), "--trip", "2026-08_selector-parity",
            ])
            self.assertEqual(c_sw, 0, e_sw)
            c_sc, _, e_sc = run_cli_quiet([
                "energy", "scenario", "--no-chart", "--pack-delta-lb", "4.0",
                "--config", str(root / "config.yml"), "--trip", "2026-08_selector-parity",
            ])
            self.assertEqual(c_sc, 0, e_sc)
            self.assertEqual(load_yaml_file(rc_path)["_lock_meta"]["command"], "energy")

            # Verify cairn excel --all overrides default_days=["1"] and writes both day tabs
            c_xl, _, e_xl = run_cli_quiet([
                "excel", "--config", str(root / "config.yml"), "--trip", "2026-08_selector-parity", "--all",
            ])
            self.assertEqual(c_xl, 0, e_xl)
            wb = openpyxl.load_workbook(tdir / "output" / "gpx_tracks.xlsx", read_only=True)
            try:
                day_tabs = [name for name in wb.sheetnames if name.startswith("D0")]
                self.assertEqual(len(day_tabs), 2)
            finally:
                wb.close()

            # Contradictory --day + --all exits cleanly with code 2 across all 4 newly symmetrical stages
            for stage_cmd in ("weather", "biometrics", "energy", "excel"):
                c_bad, _, e_bad = run_cli_quiet([
                    stage_cmd, "--config", str(root / "config.yml"),
                    "--trip", "2026-08_selector-parity", "--day", "1", "--all",
                ])
                self.assertEqual(c_bad, 2, stage_cmd)
                self.assertIn("Cannot combine --day with --all", e_bad)

    def test_timeline_domain_models_and_service_edge_hardening(self) -> None:
        """Verify Layer-0 Timeline models, NoData DEM masking, 3DEP chunking, tiles, ExifTool, and Drive query escaping."""
        tp = TimelinePoint(36.1, -112.1, datetime(2026, 8, 10, 12, 0, tzinfo=timezone.utc))
        tv = TimelineVisit(36.1, -112.1, tp.time_utc, tp.time_utc)
        ta = TimelineActivity(tp.time_utc, tp.time_utc, "HIKING", "foot-hiking")
        self.assertEqual((tp.ts > 0.0, tv.lat, ta.mapped_profile), (True, 36.1, "foot-hiking"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tl_p = root / "tl_bad_floats.json"
            tl_p.write_text(json.dumps({
                "semanticSegments": [{
                    "startTime": "2026-08-10T12:00:00Z",
                    "timelinePath": [{"point": "36.1000, -112.1000", "durationMinutesOffsetFromStartTime": "bad"}],
                    "activity": {"topCandidate": {"type": "HIKING", "probability": "nan"}, "distanceMeters": "bad"},
                }]
            }), encoding="utf-8")
            self.assertEqual(load_google_timeline(tl_p).total_points_kept, 1)

            bounds = compute_framed_mercator_bounds([(-112.1, 36.1), (-112.0, 36.2)], 1.5, 0.1, 0.2)
            xmin, xmax, ymin, ymax = bounds
            cache_key = f"3dep_v1|{xmin:.1f},{ymin:.1f},{xmax:.1f},{ymax:.1f}|64x64"
            tif_p = root / "cache" / "3dep_dem" / f"{hashlib.sha1(cache_key.encode('utf-8')).hexdigest()[:20]}.tif"
            tif_p.parent.mkdir(parents=True, exist_ok=True)
            grid_m = np.full((64, 64), 2000.0, dtype=np.float32)
            grid_m[:20, :20] = -9999.0
            Image.fromarray(grid_m, mode="F").save(tif_p, format="TIFF")
            dem_ft = fetch_cached_dem_grid(bounds, 64, 64, root / "cache", offline=True, max_dim=64)
            self.assertIsNone(bilinear_sample_dem_m(dem_ft, bounds, 36.21, -112.11))
            self.assertAlmostEqual(bilinear_sample_dem_m(dem_ft, bounds, 36.10, -112.00) or 0.0, 2000.0, places=1)

            cfg = load_config(REPO_ROOT / "config.yml", require_trip=False)
            us_pts = [TrackPointRec(35.0 + i * 0.25, -111.0, None, tp.time_utc) for i in range(22)]
            us_pts.append(TrackPointRec(23.0, -110.0, 800.0, tp.time_utc))
            with patch("cairn_log.services.elevation.fetch_cached_dem_grid", return_value=np.full((8, 8), 3280.839895)) as m_dem:
                self.assertIn(
                    "3dep",
                    enrich_track_elevations(
                        us_pts,
                        api_key=None,
                        offline=True,
                        elevation_source=cfg.photo_gpx.elevation_source,
                        dem_cache_dir=cfg.maps.tile_cache_dir,
                        ors_cache_dir=cfg.photo_gpx.cache_dir,
                    ),
                )
                self.assertGreaterEqual(m_dem.call_count, 20)
                self.assertAlmostEqual(us_pts[21].ele_m or 0.0, 1000.0, places=1)
                self.assertAlmostEqual(us_pts[-1].ele_m or 0.0, 800.0, places=1)

            one_tile = Image.new("RGBA", (256, 256), (40, 60, 80, 255))
            with patch("cairn_log.services.tiles._fetch_single_tile", side_effect=[one_tile] + [None] * 30):
                _, had_t = fetch_basemap_image(
                    resolve_basemap_preset("usgs_topo"), (-1.25e7, -1.24e7, 4.3e6, 4.4e6),
                    400, 300, root / "tiles", offline=True, contour_color="#GGGGGG",
                )
                self.assertFalse(had_t)

            rec_dash = build_exiftool_record(Path("-leading_dash.jpg"), caption="2026", title="10420")
            self.assertEqual(rec_dash["SourceFile"], "./-leading_dash.jpg")
            seen_args: list[str] = []

            def fake_exif_run(cmd: list[str], **_kw: object) -> MagicMock:
                """Capture ExifTool ``-@`` argfile entry and return numeric JSON tags."""
                seen_args.append(Path(cmd[cmd.index("-@") + 1]).read_text(encoding="utf-8").strip())
                return MagicMock(returncode=0, stderr="", stdout=json.dumps([{
                    "SourceFile": Path("./-leading_dash.jpg").resolve().as_posix(), "Description": 2026, "Title": 10420,
                }]))

            with patch("cairn_log.services.exiftool.subprocess.run", side_effect=fake_exif_run):
                run_exiftool_batch(Path("/usr/bin/exiftool"), [{"SourceFile": "-leading_dash.jpg"}])
                self.assertEqual(verify_exiftool_readback(Path("/usr/bin/exiftool"), [rec_dash]), [])
            self.assertEqual(seen_args, ["./-leading_dash.jpg", "./-leading_dash.jpg"])

            xlsx_p, tok_p = root / "tracks.xlsx", root / "token.json"
            xlsx_p.write_bytes(b"PK")
            tok_p.write_text("{}", encoding="utf-8")
            fake_svc = MagicMock()
            fake_svc.files.return_value.list.return_value.execute.return_value = {"files": []}
            fake_svc.files.return_value.create.return_value.execute.return_value = {"id": "id1", "webViewLink": "u"}
            fake_creds = MagicMock(from_authorized_user_file=MagicMock(return_value=MagicMock(valid=True)))
            fake_mods = {
                "google": types.ModuleType("google"),
                "google.auth": types.ModuleType("google.auth"),
                "google.auth.transport": types.ModuleType("google.auth.transport"),
                "google.auth.transport.requests": types.SimpleNamespace(Request=MagicMock()),
                "google.oauth2": types.ModuleType("google.oauth2"),
                "google.oauth2.credentials": types.SimpleNamespace(Credentials=fake_creds),
                "google_auth_oauthlib": types.ModuleType("google_auth_oauthlib"),
                "google_auth_oauthlib.flow": types.SimpleNamespace(InstalledAppFlow=MagicMock()),
                "googleapiclient": types.ModuleType("googleapiclient"),
                "googleapiclient.discovery": types.SimpleNamespace(build=MagicMock(return_value=fake_svc)),
                "googleapiclient.http": types.SimpleNamespace(MediaFileUpload=MagicMock()),
            }
            with patch.dict("sys.modules", fake_mods):
                upload_workbook_to_google_sheet(xlsx_p, sheet_title="S", credentials_path=root / "c.json", token_path=tok_p, folder_id="dir'1\\2")
            self.assertIn("'dir\\'1\\\\2' in parents", fake_svc.files.return_value.list.call_args.kwargs["q"])


if __name__ == "__main__":
    unittest.main()
