"""
cairn-log :: Config Isolation, CLI Flag Parity & Current-State Doc Ratchets
===========================================================================

Verifies locked-archive workstation isolation across ``shared/athlete_profile.yml``,
``shared/food_catalog.yml``, ``shared/Timeline.json``, and ``shared/telemetry.sqlite``,
along with archival slice refresh semantics, global CLI command isolation, and
section-scoped CLI/documentation parity.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import re
import shlex
import shutil
import tempfile
import unittest

from tests.helpers import REPO_ROOT, ensure_gpxpy_available, run_cli_quiet, write_synthetic_gpx

from cairn_log.cli import build_cli_parser, iter_cli_command_specs
from cairn_log.config import load_config, save_trip_lock
from cairn_log.config.schema import build_shared_starter_templates
from cairn_log.domain.yaml_io import load_yaml_file
from cairn_log.services.exiftool import build_exiftool_record, resolve_exiftool_binary
from cairn_log.core.biometrics import analyze_trip_biometrics
from cairn_log.core.energy import analyze_trip_energy
from cairn_log.core.pack_state import AthleteProfile, load_fuel_log_model
from cairn_log.core.telemetry_db import TelemetryDB
from cairn_log.core.weather import analyze_trip_weather
from cairn_log.domain.telemetry_models import BioStepRow, DeviceRecord, WeatherRow, iso_to_utc_ms

ensure_gpxpy_available()

SAMPLE_TRACK_COORDS: list[tuple[float, float, float]] = [
    (36.0500, -112.1400, 2000.0),
    (36.0550, -112.1350, 2050.0),
    (36.0600, -112.1300, 2120.0),
]


class TestLens4ConfigCliAndDocs(unittest.TestCase):
    """Regression and ratchet tests for config isolation, CLI parity, and current-state docs."""

    def test_locked_archive_isolates_shared_athlete_catalog_sqlite_and_timeline(self) -> None:
        """Verify locked archives do not leak workstation shared YAML, Timeline.json, or SQLite rows."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy2(REPO_ROOT / "config.yml", root / "config.yml")
            shared_dir = root / "shared"
            shared_dir.mkdir()

            # Populate workstation shared/* files with distinctive host-only values
            (shared_dir / "athlete_profile.yml").write_text(
                "body_weight_lb: 255.0\nheight_in: 74.0\nage: 45\nsex: male\n",
                encoding="utf-8",
            )
            (shared_dir / "food_catalog.yml").write_text(
                "items:\n  host_only_bar:\n    label: Host Bar\n    gross_g: 60\n    net_g: 55\n    kcal: 250\n",
                encoding="utf-8",
            )
            host_tl = shared_dir / "Timeline.json"
            host_tl.write_text('{"semanticSegments": []}', encoding="utf-8")

            ts_aug10 = iso_to_utc_ms("2026-08-10T14:05:00Z")
            with TelemetryDB(shared_dir / "telemetry.sqlite", create=True) as db:
                with db.conn:
                    db.register_device(DeviceRecord("a", "Host Sensor A", "weather", "govee", None))
                    db.register_device(DeviceRecord("garmin_watch", "Host Watch", "biometrics", "garmin", None))
                    db.upsert_weather_samples([WeatherRow("a", ts_aug10, 99.5, 20.0)])
                    db.upsert_bio_steps([BioStepRow(ts_aug10, ts_aug10 + 600_000, "garmin_watch", 4321)])

            trip_dir = root / "trips" / "2026-08_locked"
            for sub in ("gpx", "weather", "biometrics", "energy"):
                (trip_dir / sub).mkdir(parents=True)
            write_synthetic_gpx(
                trip_dir / "gpx" / "2026-08-10.gpx",
                datetime(2026, 8, 10, 14, 0, tzinfo=timezone.utc),
                SAMPLE_TRACK_COORDS,
            )
            (trip_dir / "trip.yml").write_text('trip:\n  timezone: "UTC"\n', encoding="utf-8")
            (trip_dir / "fuel_log.yml").write_text(
                "pack:\n  base_weight_lb: 15.0\n"
                "days:\n  '2026-08-10':\n    intake:\n"
                "      - label: Inline Meal\n        kcal: 600\n        gross_g: 150\n        net_g: 140\n",
                encoding="utf-8",
            )

            # Unlocked active trip reads workstation shared/* resources normally
            cfg_unlocked = load_config(root / "config.yml", trip="2026-08_locked", require_trip=True)
            self.assertIsNotNone(cfg_unlocked.paths.timeline_json)
            if cfg_unlocked.paths.timeline_json is not None:
                self.assertEqual(cfg_unlocked.paths.timeline_json.resolve(), host_tl.resolve())
            unlocked_fuel = load_fuel_log_model(cfg_unlocked)
            self.assertIsNotNone(unlocked_fuel)
            if unlocked_fuel is not None:
                self.assertEqual(unlocked_fuel.athlete.body_weight_lb, 255.0)
                self.assertIn("host_only_bar", unlocked_fuel.catalog)
            unlocked_wx = analyze_trip_weather(cfg_unlocked)
            unlocked_bio = analyze_trip_biometrics(cfg_unlocked)
            self.assertIsNotNone(unlocked_wx)
            self.assertIsNotNone(unlocked_bio)
            if unlocked_wx is not None and unlocked_bio is not None:
                self.assertAlmostEqual(unlocked_wx.days[0].trail_max_f, 99.5, places=1)
                self.assertEqual(unlocked_bio.total_trip_steps, 4321)

            # Authoritative empty weather_samples.csv on unlocked trip does not fall through to SQLite
            wx_slice_csv = trip_dir / "weather" / "weather_samples.csv"
            wx_slice_csv.write_text("Timestamp,Device,Temperature_Fahrenheit,Relative_Humidity\n", encoding="utf-8")
            self.assertIsNone(analyze_trip_weather(cfg_unlocked))
            forced_wx = analyze_trip_weather(cfg_unlocked, prefer_sqlite=True)
            self.assertIsNotNone(forced_wx)
            wx_slice_csv.unlink()

            # Lock the archive WITHOUT slices or resolved_energy.yml (e.g., `cairn archive --no-*`)
            save_trip_lock(cfg_unlocked, "archive")
            cfg_locked = load_config(root / "config.yml", trip="2026-08_locked", require_trip=True)

            # F-03: Default timeline_json does not bind host shared/Timeline.json unless trip-local exists
            self.assertIsNone(cfg_locked.paths.timeline_json)
            trip_tl = trip_dir / "Timeline.json"
            trip_tl.write_text('{"semanticSegments": []}', encoding="utf-8")
            cfg_locked_local_tl = load_config(root / "config.yml", trip="2026-08_locked", require_trip=True)
            self.assertEqual(cfg_locked_local_tl.paths.timeline_json, trip_tl.resolve())
            trip_tl.unlink()

            # F-01: Locked archive without resolved_energy.yml falls back to generic schema baseline (170 lb), not host 255 lb
            locked_no_snap = load_fuel_log_model(cfg_locked)
            self.assertIsNotNone(locked_no_snap)
            if locked_no_snap is not None:
                self.assertEqual(locked_no_snap.athlete.body_weight_lb, AthleteProfile().body_weight_lb)
                self.assertEqual(locked_no_snap.catalog, {})
            refreshed_from_shared = load_fuel_log_model(cfg_locked, prefer_shared=True)
            self.assertIsNotNone(refreshed_from_shared)
            if refreshed_from_shared is not None:
                self.assertEqual(refreshed_from_shared.athlete.body_weight_lb, 255.0)
                self.assertIn("host_only_bar", refreshed_from_shared.catalog)

            # F-01: Locked archive WITH resolved_energy.yml and food_catalog: {} does not leak host food_catalog.yml
            (trip_dir / "energy" / "resolved_energy.yml").write_text(
                "schema_version: 1\n"
                "athlete:\n  body_weight_lb: 162.0\n  height_in: 68.0\n  age: 32\n  sex: female\n"
                "food_catalog: {}\n"
                "fuel_log:\n  pack:\n    base_weight_lb: 15.0\n",
                encoding="utf-8",
            )
            locked_empty_cat = load_fuel_log_model(cfg_locked)
            self.assertIsNotNone(locked_empty_cat)
            if locked_empty_cat is not None:
                self.assertEqual(locked_empty_cat.athlete.body_weight_lb, 162.0)
                self.assertEqual(locked_empty_cat.catalog, {})
            en_locked = analyze_trip_energy(cfg_locked)
            self.assertIsNotNone(en_locked)
            if en_locked is not None:
                expected_bmr = round(AthleteProfile(162.0, 68.0, 32, "female").bmr_kcal_day, 1)
                self.assertAlmostEqual(en_locked.days[0].bmr_kcal, expected_bmr, places=1)

            # F-02: Locked archive without weather/biometrics CSV slices does not query host shared/telemetry.sqlite
            self.assertIsNone(analyze_trip_weather(cfg_locked))
            self.assertIsNone(analyze_trip_biometrics(cfg_locked))
            self.assertIsNotNone(analyze_trip_weather(cfg_locked, prefer_sqlite=True))
            self.assertIsNotNone(analyze_trip_biometrics(cfg_locked, prefer_sqlite=True))


    def test_archive_slice_refreshes_from_sqlite_and_day_filter_preserves_full_slices(self) -> None:
        """Verify --archive-slice refreshes stale CSV slices from SQLite and --day preserves multi-day slices."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy2(REPO_ROOT / "config.yml", root / "config.yml")
            shared_dir = root / "shared"
            shared_dir.mkdir()
            (shared_dir / "athlete_profile.yml").write_text(
                "body_weight_lb: 170.0\nheight_in: 70.0\nage: 35\nsex: male\n",
                encoding="utf-8",
            )

            ts_d1 = iso_to_utc_ms("2026-08-10T14:05:00Z")
            ts_d2 = iso_to_utc_ms("2026-08-11T14:05:00Z")
            with TelemetryDB(shared_dir / "telemetry.sqlite", create=True) as db:
                with db.conn:
                    db.register_device(DeviceRecord("a", "Sensor A", "weather", "govee", None))
                    db.register_device(DeviceRecord("garmin_watch", "Watch", "biometrics", "garmin", None))
                    db.upsert_weather_samples([
                        WeatherRow("a", ts_d1, 71.0, 35.0),
                        WeatherRow("a", ts_d2, 79.0, 30.0),
                    ])
                    db.upsert_bio_steps([
                        BioStepRow(ts_d1, ts_d1 + 600_000, "garmin_watch", 5000),
                        BioStepRow(ts_d2, ts_d2 + 600_000, "garmin_watch", 6200),
                    ])

            trip_dir = root / "trips" / "2026-08_twoday"
            for sub in ("gpx", "weather", "biometrics", "energy"):
                (trip_dir / sub).mkdir(parents=True)
            write_synthetic_gpx(
                trip_dir / "gpx" / "2026-08-10.gpx",
                datetime(2026, 8, 10, 14, 0, tzinfo=timezone.utc),
                SAMPLE_TRACK_COORDS,
            )
            write_synthetic_gpx(
                trip_dir / "gpx" / "2026-08-11.gpx",
                datetime(2026, 8, 11, 14, 0, tzinfo=timezone.utc),
                SAMPLE_TRACK_COORDS,
            )
            (trip_dir / "trip.yml").write_text('trip:\n  timezone: "UTC"\n', encoding="utf-8")
            (trip_dir / "fuel_log.yml").write_text(
                "pack:\n  base_weight_lb: 18.0\n"
                "days:\n"
                "  '2026-08-10':\n    intake:\n      - label: Day1 Ration\n        kcal: 700\n"
                "  '2026-08-11':\n    intake:\n      - label: Day2 Ration\n        kcal: 800\n",
                encoding="utf-8",
            )

            # Seed stale on-disk CSV slices (50.0 F and 100 steps) that differ from updated SQLite (71/79 F and 5000/6200 steps)
            wx_slice = trip_dir / "weather" / "weather_samples.csv"
            wx_slice.write_text(
                "Timestamp,Device,Temperature_Fahrenheit,Relative_Humidity\n"
                "2026-08-10T14:05:00Z,a,50.00,40.0\n",
                encoding="utf-8",
            )
            bio_slice = trip_dir / "biometrics" / "biometrics_steps.csv"
            bio_slice.write_text(
                "Start_UTC,End_UTC,Source,Steps\n"
                "2026-08-10T14:05:00Z,2026-08-10T14:15:00Z,garmin_watch,100\n",
                encoding="utf-8",
            )

            # F-04 & F-05: Running `--day 1 --archive-slice` refreshes BOTH the rendered report AND the full 2-day slice from SQLite
            rc_bio, _, err_bio = run_cli_quiet([
                "biometrics", "--config", str(root / "config.yml"), "--trip", "2026-08_twoday",
                "--day", "1", "--archive-slice", "--no-chart",
            ])
            self.assertEqual(rc_bio, 0, err_bio)
            bio_md = (trip_dir / "output" / "_biometrics_log.md").read_text(encoding="utf-8")
            self.assertIn("5,000", bio_md)
            self.assertNotIn("2026-08-11", bio_md)
            bio_csv_lines = bio_slice.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(bio_csv_lines), 3)
            self.assertIn(",5000", bio_slice.read_text(encoding="utf-8"))
            self.assertIn(",6200", bio_slice.read_text(encoding="utf-8"))

            rc_wx, _, err_wx = run_cli_quiet([
                "weather", "--config", str(root / "config.yml"), "--trip", "2026-08_twoday",
                "--day", "1", "--archive-slice", "--no-chart",
            ])
            self.assertEqual(rc_wx, 0, err_wx)
            wx_md = (trip_dir / "output" / "_weather_log.md").read_text(encoding="utf-8")
            self.assertIn("71.0", wx_md)
            self.assertNotIn("2026-08-11", wx_md)
            wx_csv_txt = wx_slice.read_text(encoding="utf-8")
            self.assertIn("71.00", wx_csv_txt)
            self.assertIn("79.00", wx_csv_txt)

            # F-05: Full `cairn energy` writes 2-day resolved_energy.yml; subsequent `cairn energy --day 1` does NOT overwrite it
            rc_en_full, _, err_en_full = run_cli_quiet([
                "energy", "--config", str(root / "config.yml"), "--trip", "2026-08_twoday", "--no-chart",
            ])
            self.assertEqual(rc_en_full, 0, err_en_full)
            snap_path = trip_dir / "energy" / "resolved_energy.yml"
            snap_full = load_yaml_file(snap_path)
            self.assertEqual(sorted(snap_full["fuel_log"]["days"].keys()), ["2026-08-10", "2026-08-11"])
            self.assertEqual(float(snap_full["athlete"]["body_weight_lb"]), 170.0)

            # Mutate shared athlete_profile.yml, then run scoped `--day 1` WITHOUT `--archive-slice`: snapshot stays untouched at 2 days / 170 lb
            (shared_dir / "athlete_profile.yml").write_text(
                "body_weight_lb: 195.0\nheight_in: 70.0\nage: 35\nsex: male\n",
                encoding="utf-8",
            )
            rc_en_d1, _, err_en_d1 = run_cli_quiet([
                "energy", "--config", str(root / "config.yml"), "--trip", "2026-08_twoday",
                "--day", "1", "--no-chart",
            ])
            self.assertEqual(rc_en_d1, 0, err_en_d1)
            snap_after_d1 = load_yaml_file(snap_path)
            self.assertEqual(sorted(snap_after_d1["fuel_log"]["days"].keys()), ["2026-08-10", "2026-08-11"])
            self.assertEqual(float(snap_after_d1["athlete"]["body_weight_lb"]), 170.0)

            # Explicit `--day 1 --archive-slice` refreshes resolved_energy.yml across ALL 2 days with the updated 195 lb profile
            rc_en_ref, _, err_en_ref = run_cli_quiet([
                "energy", "--config", str(root / "config.yml"), "--trip", "2026-08_twoday",
                "--day", "1", "--archive-slice", "--no-chart",
            ])
            self.assertEqual(rc_en_ref, 0, err_en_ref)
            snap_refreshed = load_yaml_file(snap_path)
            self.assertEqual(sorted(snap_refreshed["fuel_log"]["days"].keys()), ["2026-08-10", "2026-08-11"])
            self.assertEqual(float(snap_refreshed["athlete"]["body_weight_lb"]), 195.0)

    def test_global_clean_cache_does_not_autobind_sole_trip(self) -> None:
        """Verify global `cairn clean-cache` without `--trip` ignores a sole trip's `trip.yml`."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy2(REPO_ROOT / "config.yml", root / "config.yml")
            sole_trip = root / "trips" / "2026-08_wip"
            sole_trip.mkdir(parents=True)
            (sole_trip / "trip.yml").write_text('maps:\n  basemap: "invalid_wip_preset"\n', encoding="utf-8")

            tile_file = root / ".cache" / "tiles" / "usgs_topo" / "12" / "780" / "1590.png"
            tile_file.parent.mkdir(parents=True)
            tile_file.write_bytes(b"tile")

            # Global clean-cache without --trip does not parse sole_trip/trip.yml and purges repo cache cleanly
            rc_global, out_global, err_global = run_cli_quiet([
                "clean-cache", "--config", str(root / "config.yml"), "--tiles",
            ])
            self.assertEqual(rc_global, 0, err_global)
            self.assertIn("Removed tiles", out_global)
            self.assertFalse(tile_file.exists())

            # Passing explicit --trip still loads and validates that trip's trip.yml
            rc_explicit, _, err_explicit = run_cli_quiet([
                "clean-cache", "--config", str(root / "config.yml"), "--trip", "2026-08_wip", "--dry-run",
            ])
            self.assertEqual(rc_explicit, 2)
            self.assertIn("invalid_wip_preset", err_explicit)


    def test_precedence_comments_and_section_scoped_cli_reference_parity(self) -> None:
        """Verify trip.lock.yml precedence headers, per-section CLI flag parity, and fenced doc CLI examples."""
        # F-07: Configuration precedence headers include portable trip.lock.yml
        cfg_header = "\n".join((REPO_ROOT / "config.yml").read_text(encoding="utf-8").splitlines()[:12])
        user_example_hdr = "\n".join((REPO_ROOT / "examples" / "user.example.yml").read_text(encoding="utf-8").splitlines()[:4])
        starter_user_hdr = build_shared_starter_templates()["user.yml"].splitlines()[0]
        self.assertIn("trip.lock.yml", cfg_header)
        self.assertIn("trip.lock.yml", user_example_hdr)
        self.assertIn("trip.lock.yml", starter_user_hdr)

        # F-08 & F-14: Section-scoped flag completeness, zero duplicate option rows, and zero stray flags
        cli_doc = (REPO_ROOT / "docs" / "cli-reference.md").read_text(encoding="utf-8")
        heading_re = re.compile(r"^(#{3,4})\s+`cairn\s+([^`]+)`\s*$", re.MULTILINE)
        matches = list(heading_re.finditer(cli_doc))
        sections: dict[str, str] = {}
        for idx, match in enumerate(matches):
            cmd_name = match.group(2).strip()
            sec_start = match.end()
            sec_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(cli_doc)
            sections[cmd_name] = cli_doc[sec_start:sec_end]

        _, top_specs = iter_cli_command_specs()
        all_specs = [*top_specs, *(nested for sp in top_specs for nested in sp.nested)]
        self.assertEqual(len(sections), len(all_specs))

        for spec in all_specs:
            self.assertIn(spec.name, sections)
            sec_body = sections[spec.name]
            expected_non_global = [fl for fl in spec.flags if fl not in ("--config", "--trip")]
            for fl in expected_non_global:
                self.assertIn(
                    f"`{fl}`",
                    sec_body,
                    f"docs/cli-reference.md section 'cairn {spec.name}' is missing flag `{fl}`",
                )

            table_flags = [
                row_m.group(1)
                for ln in sec_body.splitlines()
                for row_m in [re.match(r"^\|\s*`(--[a-z0-9][a-z0-9_-]*)`\s*\|", ln.strip())]
                if row_m
            ]
            self.assertEqual(
                len(table_flags),
                len(set(table_flags)),
                f"Duplicate flag row(s) in docs/cli-reference.md 'cairn {spec.name}': {table_flags}",
            )
            self.assertEqual(
                set(table_flags),
                set(expected_non_global),
                f"Mismatched table flags in 'cairn {spec.name}': got {sorted(table_flags)} vs {sorted(expected_non_global)}",
            )

        # F-14: Parse every concrete fenced CLI invocation across cairn.py, README.md, and docs/*.md
        cli_parser, _ = build_cli_parser()
        doc_paths = [
            REPO_ROOT / "cairn.py",
            REPO_ROOT / "README.md",
            *sorted((REPO_ROOT / "docs").glob("*.md")),
        ]
        parsed_count = 0
        for doc_p in doc_paths:
            is_launcher = doc_p.name == "cairn.py"
            in_fence = False
            buf = ""
            for raw_ln in doc_p.read_text(encoding="utf-8").splitlines():
                s = raw_ln.strip()
                if s.startswith("```"):
                    in_fence = not in_fence
                    buf = ""
                    continue
                if not in_fence and not is_launcher:
                    continue
                code_part = s.split(" #", 1)[0].strip()
                if not buf and not (code_part.startswith("cairn ") or code_part.startswith("python cairn.py ")):
                    continue
                if code_part.endswith("\\"):
                    buf += code_part[:-1] + " "
                    continue
                full_cmd = (buf + code_part).strip()
                buf = ""
                if any(tok in full_cmd for tok in ("<", "...", "[")):
                    continue
                toks = shlex.split(full_cmd)
                argv = toks[2:] if toks[0] == "python" else toks[1:]
                if any(fl in ("-h", "--help", "--version") for fl in argv):
                    continue
                ns = cli_parser.parse_args(argv)
                self.assertIsNotNone(getattr(ns, "command", None), f"Failed command parse in {doc_p.name}: {full_cmd}")
                parsed_count += 1
        self.assertGreaterEqual(parsed_count, 40)

    def test_current_state_docs_match_exiftool_excel_journal_and_schemas(self) -> None:
        """Verify current-state docs align with ExifTool tags, Excel headers, journal web video copy, and schemas."""
        cli_doc = (REPO_ROOT / "docs" / "cli-reference.md").read_text(encoding="utf-8")
        cfg_doc = (REPO_ROOT / "docs" / "configuration-and-schemas.md").read_text(encoding="utf-8")
        tele_doc = (REPO_ROOT / "docs" / "telemetry-and-energy.md").read_text(encoding="utf-8")
        story_doc = (REPO_ROOT / "docs" / "storytelling-workflow.md").read_text(encoding="utf-8")
        req_txt = (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8")

        # F-09 & F-06: Zero-arg ingest shared/ scan, status directory count, and non-auto-binding clean-cache
        self.assertIn("scans `shared/`", cli_doc)
        self.assertNotIn("accessible external photo counts", cli_doc)
        self.assertIn("do not auto-bind a sole trip workspace", cli_doc)

        # F-10: Raw video container copy privacy note in journal --media-mode web
        self.assertIn("media/video/", cli_doc)
        self.assertIn("QuickTime", cli_doc)
        self.assertIn("media/video/", story_doc)
        self.assertIn("QuickTime", story_doc)

        # F-11: Format-specific ExifTool records and Windows winget install hint
        self.assertIn("winget install OliverBetz.ExifTool", req_txt)
        with tempfile.TemporaryDirectory() as tmp:
            missing_bin = Path(tmp) / "nonexistent_exiftool_bin"
            with self.assertRaises(FileNotFoundError):
                resolve_exiftool_binary(missing_bin, None)
        exiftool_src = (REPO_ROOT / "src" / "cairn_log" / "services" / "exiftool.py").read_text(encoding="utf-8")
        self.assertIn("winget install OliverBetz.ExifTool", exiftool_src)

        jpg_rec = build_exiftool_record(Path("a.jpg"), caption="C", title="T", tags=["#x"])
        png_rec = build_exiftool_record(Path("a.png"), caption="C", title="T", tags=["#x"])
        heic_rec = build_exiftool_record(Path("a.heic"), caption="C", title="T", tags=["#x"])
        mp4_rec = build_exiftool_record(Path("a.mp4"), caption="C", title="T", tags=["#x"])
        self.assertIn("EXIF:XPKeywords", jpg_rec)
        self.assertIn("PNG:Description", png_rec)
        self.assertNotIn("IPTC:Caption-Abstract", png_rec)
        self.assertNotIn("IPTC:Caption-Abstract", heic_rec)
        self.assertIn("ItemList:Description", mp4_rec)
        for expected_tag in ("EXIF:XPComment", "PNG:Description", "ItemList:Description", "QuickTime:Keywords"):
            self.assertIn(f"`{expected_tag}`", story_doc)
        self.assertIn("`QuickTime:Keywords`", cli_doc)
        self.assertNotIn("caption + story composite", cfg_doc)

        # F-12: bio_resolution.py reference, LibreView record metrics, and accurate Excel columns
        self.assertIn("`domain/bio_resolution.py`", tele_doc)
        self.assertNotIn("`domain/telemetry_models.py` resolves conflicts", tele_doc)
        self.assertIn("`glucose_scan_mg_dl`", tele_doc)
        self.assertIn("`glucose_strip_mg_dl`", tele_doc)
        self.assertNotIn("night shelter classification, warmth benefit", tele_doc)
        self.assertNotIn("macros, trail carbs/hr", tele_doc)

        # F-13: ?social=1 UI buttons matching app.js and schema fields (water_mix_ml, exclude_dirs, [secret]/[personal])
        self.assertIn("Copy ## Story", story_doc)
        self.assertIn("Copy + #Tags", story_doc)
        self.assertIn("Hide Posted Units", story_doc)
        self.assertNotIn("quick download links", story_doc)
        self.assertIn("`water_mix_ml`", cfg_doc)
        self.assertIn("`exclude_dirs", cfg_doc)
        self.assertIn("`[secret]`", cfg_doc)
        self.assertIn("`[personal]`", cfg_doc)


    def test_3dep_dem_cache_self_heal_gnis_sublayers_and_cliff_contour_feathering(self) -> None:
        """Verify 3DEP RSP_BilinearInterpolation + corrupt-cache healing, GNIS sublayers/multipoints, and cliff masking."""
        import hashlib
        import io
        import json
        from unittest.mock import MagicMock, patch
        import matplotlib.pyplot as plt
        import numpy as np
        from PIL import Image
        from cairn_log.config import CairnConfig
        from cairn_log.domain.geo import compute_framed_mercator_bounds
        from cairn_log.renderers.map_contours import draw_dem_contours
        from cairn_log.renderers.map_decorations import draw_named_waypoints
        from cairn_log.services.dem import fetch_cached_dem_grid
        from cairn_log.services.gnis import GNIS_FEATURE_LAYER_IDS, fetch_gnis_features

        bounds = compute_framed_mercator_bounds([(-112.225, 36.055), (-112.210, 36.065)], 2.28, 0.14, 0.35)
        xmin, xmax, ymin, ymax = bounds

        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp) / "tiles"
            # 1. Poisoned non-TIFF cache file must be unlinked and replaced by valid float32 TIFF using RSP_BilinearInterpolation
            cache_key = f"3dep_v1|{xmin:.1f},{ymin:.1f},{xmax:.1f},{ymax:.1f}|64x64"
            tif_p = cache_dir / "3dep_dem" / f"{hashlib.sha1(cache_key.encode('utf-8')).hexdigest()[:20]}.tif"
            tif_p.parent.mkdir(parents=True, exist_ok=True)
            tif_p.write_bytes(b'{"error":{"code":400,"message":"Invalid interpolation"}}' * 8)

            valid_buf = io.BytesIO()
            Image.fromarray(np.linspace(1400.0, 2000.0, 64 * 64, dtype=np.float32).reshape(64, 64), mode="F").save(
                valid_buf, format="TIFF"
            )
            seen_dem_urls: list[str] = []

            def fake_dem_urlopen(req: object, **_kw: object) -> MagicMock:
                """Verify clean RSP_BilinearInterpolation parameter and return a valid float32 GeoTIFF."""
                url = getattr(req, "full_url", str(req))
                seen_dem_urls.append(url)
                cm = MagicMock()
                cm.__enter__.return_value.read.return_value = valid_buf.getvalue()
                return cm

            with patch("urllib.request.urlopen", side_effect=fake_dem_urlopen):
                dem_ft = fetch_cached_dem_grid(bounds, 64, 64, cache_dir, offline=False, max_dim=64)
            self.assertIsNotNone(dem_ft)
            self.assertEqual(len(seen_dem_urls), 1)
            self.assertIn("interpolation=RSP_BilinearInterpolation", seen_dem_urls[0])
            self.assertNotIn("%2BRSP_BilinearInterpolation", seen_dem_urls[0])
            self.assertEqual(tif_p.read_bytes()[:4], b"II*\x00")

            # 2. GNIS queries feature sublayers (5, 7, 6, ...), parses Point + Multipoint, and labels spring near endpoint pin
            self.assertIn(5, GNIS_FEATURE_LAYER_IDS)
            self.assertIn(7, GNIS_FEATURE_LAYER_IDS)

            def fake_gnis_urlopen(req: object, **_kw: object) -> MagicMock:
                """Return Point Spring on layer 7 and Multipoint Cliff on layer 5."""
                url = getattr(req, "full_url", str(req))
                if "/7/query?" in url:
                    body = {
                        "features": [{
                            "attributes": {"gaz_name": "Santa Maria Spring", "gaz_featureclass": "Spring"},
                            "geometry": {"x": -112.22206, "y": 36.06014},
                        }]
                    }
                elif "/5/query?" in url:
                    body = {
                        "features": [{
                            "attributes": {"gaz_name": "Cathedral Stairs", "gaz_featureclass": "Cliff"},
                            "geometry": {"points": [[-112.2180, 36.0580]]},
                        }]
                    }
                else:
                    body = {"features": []}
                cm = MagicMock()
                cm.__enter__.return_value.read.return_value = json.dumps(body).encode("utf-8")
                return cm

            with patch("urllib.request.urlopen", side_effect=fake_gnis_urlopen):
                feats = fetch_gnis_features(bounds, cache_dir, offline=False)
            self.assertEqual([f["name"] for f in feats], ["Santa Maria Spring", "Cathedral Stairs"])

            # Verify Santa Maria Spring still places its label even when an End pin sits right on top of its coordinates
            from cairn_log.domain.geo import lonlat_to_mercator, mercator_to_px

            fig, ax = plt.subplots()
            try:
                smx, smy = lonlat_to_mercator(-112.22206, 36.06014)
                epx, epy = mercator_to_px(smx, smy, bounds, 1474, 646)
                end_avoid = [(epx - 15.0, epy - 15.0, epx + 15.0, epy + 15.0)]
                placed = draw_named_waypoints(
                    ax, [], bounds, panel_w_px=1474, panel_h_px=646, gnis_features=feats, avoid_boxes_px=end_avoid
                )
                self.assertGreaterEqual(len(placed), 2)
                rendered_texts = [t.get_text() for t in ax.texts]
                self.assertIn("Santa Maria Spring", rendered_texts)

                # 3. Sheer cliff + gentle bench DEM: minor contours mask sheer cliff cells while index polylines stay continuous
                y_n = np.linspace(0.0, 1.0, 120)[:, None] * np.ones((1, 240))
                canyon_dem = np.interp(y_n, [0.0, 0.20, 0.23, 0.85, 1.0], [6800.0, 6600.0, 4200.0, 3600.0, 3500.0])
                idx_polys = draw_dem_contours(ax, canyon_dem, bounds, 1474, 646, CairnConfig(), is_overview=False)
                self.assertGreaterEqual(len(idx_polys), 4)
            finally:
                plt.close(fig)


    def test_hourly_chart_xaxis_midnight_labels_noon_major_and_06_18_minor_ticks(self) -> None:
        """Verify hourly chart midnight/noon/06/18 ticks and dual-sensor Temp + RH labeling in render_weather_chart."""
        from datetime import datetime, timedelta, timezone
        from types import SimpleNamespace
        from unittest.mock import patch
        import matplotlib.pyplot as plt
        from cairn_log.core.weather import CalibrationResult, HourlyWeatherRow, NightMicroclimate, TripWeatherReport, WeatherSourceInfo
        from cairn_log.renderers.charts import configure_hourly_xaxis, format_weather_sensor_label, render_energy_chart, render_weather_chart

        self.assertEqual(format_weather_sensor_label("a", "Sensor A"), "Sensor A")
        self.assertEqual(format_weather_sensor_label("b", "Tent Mesh"), "B: Tent Mesh")

        tz_mst = timezone(timedelta(hours=-7))
        t0 = datetime(2026, 11, 22, 0, 0, tzinfo=tz_mst)
        hrs = [
            SimpleNamespace(
                date_str=(t0 + timedelta(hours=i)).strftime("%Y-%m-%d"),
                hour_local=t0 + timedelta(hours=i),
                total_burn_kcal=80.0 + (200.0 if 8 <= (i % 24) <= 15 else 0.0),
                intake_kcal=600.0 if (i % 24) in (7, 12, 18) else 0.0,
                cum_balance_kcal=float(i * 5 - 120),
                base_weight_lb=15.2,
                food_rem_lb=max(2.0, 15.0 - 0.06 * i),
                trash_lb=0.01 * i,
                pack_weight_lb=max(20.0, 41.4 - 0.08 * i),
            )
            for i in range(48)
        ]

        fig, ax = plt.subplots()
        try:
            ax.plot(range(len(hrs)), [r.pack_weight_lb for r in hrs])
            configure_hourly_xaxis(ax, hrs)
            self.assertEqual(list(ax.get_xticks()), [0, 12, 24, 36])
            self.assertEqual([t.get_text() for t in ax.get_xticklabels()], ["11-22 00:00", "", "11-23 00:00", ""])
            self.assertEqual(list(ax.get_xticks(minor=True)), [6, 18, 30, 42])
        finally:
            plt.close(fig)

        with tempfile.TemporaryDirectory() as tmp:
            out_png = Path(tmp) / "_energy_chart.png"
            fake_rep = SimpleNamespace(
                trip_slug="2026-11-22-grand-canyon-np",
                total_tdee_kcal=5200.0,
                pack_start_lb=41.4,
                pack_end_lb=37.6,
                hourly_rows=hrs,
            )
            render_energy_chart(fake_rep, out_png)  # type: ignore[arg-type]
            self.assertTrue(out_png.is_file())

            # Verify dual-sensor weather chart plots and labels BOTH sensors on BOTH Temp (axes[0]) and RH (axes[1]) panels
            wx_hrs = [
                HourlyWeatherRow(
                    date_str=(t0 + timedelta(hours=i)).strftime("%Y-%m-%d"),
                    hour_start_ms=int((t0 + timedelta(hours=i)).timestamp() * 1000),
                    hour_local=t0 + timedelta(hours=i),
                    phase="trail" if 8 <= (i % 24) <= 16 else "camp",
                    ambient_temp_f=48.0 + (i % 12),
                    ambient_rh_pct=50.0,
                    dew_point_f=31.0,
                    vpd_kpa=0.65,
                    abs_humidity_gm3=4.5,
                    sensor_a_temp_f=48.0 + (i % 12),
                    sensor_b_temp_f=53.0 + (i % 12),
                    sensor_a_rh_pct=50.0,
                    sensor_b_rh_pct=68.0,
                )
                for i in range(48)
            ]
            wx_rep = TripWeatherReport(
                trip_slug="2026-11-22-grand-canyon-np",
                tz_label="MST",
                sources=[
                    WeatherSourceInfo("a", "Pack Lid", "trip", "slice_csv", 1440),
                    WeatherSourceInfo("b", "Tent Mesh", "trip", "slice_csv", 1440),
                ],
                is_dual_sensor=True,
                primary_id="a",
                secondary_id="b",
                calibration=CalibrationResult(True, "auto_indoor", 500, 0.18, 0.70),
                days=[],
                nights=[
                    NightMicroclimate(
                        1, "2026-11-22", "2026-11-23", "b_inside", "B inside / A outside",
                        "b", "a", False, 41.0, t0 + timedelta(hours=29), 47.5, 6.5, 18.0, 1.4, 9.0, False, None, None,
                    )
                ],
                hourly_rows=wx_hrs,
            )
            captured_legends: list[list[str]] = []
            orig_savefig = plt.Figure.savefig

            def spy_savefig(fig_obj: plt.Figure, *s_args: object, **s_kw: object) -> None:
                """Capture legend labels from each subplot before saving PNG."""
                for sub_ax in fig_obj.axes:
                    _, lbls = sub_ax.get_legend_handles_labels()
                    captured_legends.append(list(lbls))
                orig_savefig(fig_obj, *s_args, **s_kw)

            wx_png = Path(tmp) / "_weather_chart.png"
            with patch.object(plt.Figure, "savefig", spy_savefig):
                render_weather_chart(wx_rep, wx_png)
            self.assertTrue(wx_png.is_file())
            self.assertEqual(len(captured_legends), 3)
            self.assertIn("A: Pack Lid (°F)", captured_legends[0])
            self.assertIn("B: Tent Mesh (°F)", captured_legends[0])
            self.assertIn("A: Pack Lid (% RH)", captured_legends[1])
            self.assertIn("B: Tent Mesh (% RH)", captured_legends[1])


if __name__ == "__main__":
    unittest.main()
