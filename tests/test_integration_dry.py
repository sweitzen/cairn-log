"""
cairn-log :: Cross-Module Integration, Contract Parity & DRY Consolidation Tests
================================================================================

Verifies cross-layer data contracts and shared foundational helpers across:
  1. Unified Gregorian ISO date and year-month extraction across ``domain/geo``,
     ``domain/time_windows``, ``config/loader``, and ``core/field_notes``
  2. Strict ``shared/timezone_windows.yml`` mapping validation (``end >= start``,
     valid IANA / ``UTC±HH:MM`` names, and tzdata-less fallback offset handling)
  3. Multi-date DST timezone label joining (``TripConfig.tz_label_for_dates``)
     and timestamp-specific event abbreviations on weather spikes and dawn chill
  4. Shared Layer-0 / Layer-1 primitives (``mercator_to_px`` / ``px_to_mercator``,
     ``format_elevation_range_ft``, ``load_yaml_mapping``, ``coerce_opt_finite_float``,
     ``CairnConfig.with_paths``, and ``build_shared_starter_templates``)
"""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import inspect
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import numpy as np

import re
from tests.helpers import REPO_ROOT, ensure_gpxpy_available, run_cli_quiet, write_synthetic_gpx

import cairn_log.adapters as adapters_pkg
from cairn_log.adapters import extract_timeline_offset_points, infer_govee_device_id, load_google_timeline
from cairn_log.config import load_config
from cairn_log.config.schema import build_shared_starter_templates
from cairn_log.core.energy import analyze_trip_energy
from cairn_log.core.energy_scenarios import apply_scenario_overlay, parse_sweep_spec, run_scenario_comparison
from cairn_log.core.ingest import ingest_telemetry_sources
from cairn_log.core.pack_state import load_fuel_log_model
from cairn_log.core.route_synth import clamp_monotonic_utc, write_synthesized_gpx
from cairn_log.core.telemetry_slices import BIO_SLICE_FILENAMES, load_biometrics_slices_dir
from cairn_log.core.biometrics import analyze_trip_biometrics
from cairn_log.core.field_notes import load_field_notes
from cairn_log.core.telemetry_slices import write_biometrics_slices_dir, write_weather_slice_rows
from cairn_log.core.tz_history import load_shared_timezone_windows
from cairn_log.core.weather import analyze_trip_weather, slice_unit_weather_metrics
from cairn_log.domain.constants import (
    DEM_CACHE_SUBDIR,
    GNIS_CACHE_SUBDIR,
    ORS_PROFILE_DRIVE,
    ORS_PROFILE_HIKE,
    OVERVIEW_MAP_RE,
    ROUTE_PROFILE_BREADCRUMB,
    TIMELINE_PROFILE_FLY,
)
from cairn_log.domain.geo import (
    extract_date_str,
    extract_year_month_str,
    format_elevation_range_ft,
    mercator_to_px,
    px_to_mercator,
)
from cairn_log.domain.telemetry_models import BioStepRow, WeatherRow, dt_to_utc_ms
from cairn_log.domain.time_windows import (
    event_tz_label,
    fixed_offset_tz_from_minutes,
    format_tz_label,
    is_utc_timezone_name,
    make_travel_tz_window,
)
from cairn_log.domain.yaml_io import coerce_opt_finite_float, load_yaml_file, load_yaml_mapping
from cairn_log.renderers.markdown_reports import format_weather_log_markdown
import cairn_log.services as services_pkg
from cairn_log.services.elevation import TrackPointRec, enrich_track_elevations
from cairn_log.services.ors_routing import PhotoStop, classify_leg_profile
from cairn_log.services.tiles import BASEMAP_PRESETS, export_journal_basemaps_dict

ensure_gpxpy_available()


class TestCrossModuleIntegrationAndDry(unittest.TestCase):
    """Domain-level regression tests for cross-module contracts and shared lower-layer helpers."""

    def test_gregorian_date_year_month_parity_and_field_notes_heading_validation(self) -> None:
        """Verify date/year-month extraction skips invalid leading tokens and field_notes rejects bad dates."""
        denver = ZoneInfo("America/Denver")
        mixed_slug = "batch_2025-02-29_2026-08-10_hike"
        self.assertEqual(extract_date_str(mixed_slug), "2026-08-10")
        self.assertEqual(extract_year_month_str(mixed_slug), (2026, 8))
        self.assertEqual(extract_year_month_str("2026-11_canyon-trek"), (2026, 11))
        self.assertIsNone(extract_year_month_str("no_date_tokens_here"))

        # format_tz_label must skip invalid 2025-02-29 and resolve 2026-08-10 as summer MDT
        self.assertEqual(format_tz_label("America/Denver", denver, ref_dt=mixed_slug), "MDT")

        with tempfile.TemporaryDirectory() as tmp:
            notes_path = Path(tmp) / "field_notes.md"
            notes_path.write_text(
                "## Trip Notes\n"
                "- Pack shakedown complete.\n"
                "## 2026-02-31\n"
                "- Impossible calendar heading must be ignored.\n"
                "## 2025-02-29\n"
                "- Non-leap Feb 29 heading must be ignored.\n"
                "## 2026-08-10\n"
                "- [09:15] Clear granite ridge.\n",
                encoding="utf-8",
            )
            book = load_field_notes(notes_path)
            self.assertEqual(len(book.trip_notes), 1)
            self.assertEqual(sorted(book.by_date.keys()), ["2026-08-10"])
            self.assertEqual(book.by_date["2026-08-10"][0].text, "Clear granite ridge.")

    def test_shared_timezone_windows_dict_validation_and_utc_helpers(self) -> None:
        """Verify shared/timezone_windows.yml dict entries enforce end >= start and valid IANA/UTC names."""
        self.assertTrue(is_utc_timezone_name("UTC"))
        self.assertTrue(is_utc_timezone_name("Etc/UTC"))
        self.assertTrue(is_utc_timezone_name("UTC+00:00"))
        self.assertFalse(is_utc_timezone_name("America/Denver"))

        tz_neg6, lbl_neg6 = fixed_offset_tz_from_minutes(-360)
        self.assertEqual(lbl_neg6, "UTC-06:00")
        self.assertEqual(tz_neg6.utcoffset(None), ZoneInfo("America/Denver").utcoffset(datetime(2026, 8, 10, 12)))

        with tempfile.TemporaryDirectory() as tmp:
            yp = Path(tmp) / "timezone_windows.yml"

            # 1. Inverted end < start must raise ValueError
            yp.write_text(
                "timezone_windows:\n"
                '  - start: "2026-08-15 10:00"\n'
                '    end: "2026-08-10 10:00"\n'
                '    timezone: "America/Denver"\n',
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                load_shared_timezone_windows(yp)

            # 2. Unknown IANA timezone must raise ValueError on hosts with tzdata (even if fallback_offset_hours is set)
            yp.write_text(
                "timezone_windows:\n"
                '  - start: "2026-08-10 08:00"\n'
                '    end: "2026-08-12 18:00"\n'
                '    timezone: "America/NotAZone"\n'
                "    fallback_offset_hours: -6.0\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                load_shared_timezone_windows(yp)

            # 3. Simulated tzdata-less host honors explicit fallback_offset_hours cleanly
            with patch("cairn_log.domain.time_windows.ZoneInfo", side_effect=ZoneInfoNotFoundError("no tzdata")):
                win_fb = make_travel_tz_window(
                    "2026-08-10 08:00",
                    "2026-08-12 18:00",
                    "America/Denver",
                    fallback_offset_hours=-6.0,
                )
                self.assertEqual(format_tz_label("UTC-06:00", win_fb.tz), "UTC-06:00")

            # 4. Valid dict entry loads identically to string spec
            yp.write_text(
                "timezone_windows:\n"
                '  - start: "2026-08-10 08:00"\n'
                '    end: "2026-08-12 18:00"\n'
                '    timezone: "America/Denver"\n',
                encoding="utf-8",
            )
            wins = load_shared_timezone_windows(yp)
            self.assertEqual(len(wins), 1)
            self.assertEqual(wins[0].tz_name, "America/Denver")

    def test_multidate_dst_tz_labels_and_event_local_weather_timestamps(self) -> None:
        """Verify DST-crossing trips report 'MDT/MST' and stamp event-specific MDT vs MST labels."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy2(REPO_ROOT / "config.yml", root / "config.yml")
            tdir = root / "trips" / "2026-10-31_dst-span"
            (tdir / "gpx").mkdir(parents=True)
            (tdir / "weather").mkdir(parents=True)
            (tdir / "biometrics").mkdir(parents=True)
            (tdir / "trip.yml").write_text('trip:\n  timezone: "America/Denver"\n', encoding="utf-8")

            d1_start = datetime(2026, 10, 31, 16, 0, tzinfo=timezone.utc)
            d2_start = datetime(2026, 11, 1, 17, 0, tzinfo=timezone.utc)
            write_synthetic_gpx(
                tdir / "gpx" / "2026-10-31.gpx",
                d1_start,
                [(36.06, -112.14, 2000.0), (36.08, -112.12, 2100.0)],
            )
            write_synthetic_gpx(
                tdir / "gpx" / "2026-11-01.gpx",
                d2_start,
                [(36.08, -112.12, 2100.0), (36.10, -112.10, 2200.0)],
            )

            # Populate overnight camp samples across DST fall-back night (Oct 31 evening -> Nov 1 morning)
            # plus a post-dawn shaded chill at 08:00 MST (15:00 UTC Nov 1) and noon solar spike at 12:00 MST (19:00 UTC Nov 1)
            wx_rows: list[WeatherRow] = []
            night_base = datetime(2026, 11, 1, 2, 0, tzinfo=timezone.utc)
            for m_off in range(0, 600, 15):
                ts_ms = dt_to_utc_ms(datetime.fromtimestamp(night_base.timestamp() + m_off * 60, tz=timezone.utc))
                wx_rows.append(WeatherRow("a", ts_ms, 46.0, 62.0))
                wx_rows.append(WeatherRow("b", ts_ms, 39.0, 48.0))

            t_oct_noon = dt_to_utc_ms(datetime(2026, 10, 31, 18, 0, tzinfo=timezone.utc))  # 12:00 MDT
            t_nov_dawn = dt_to_utc_ms(datetime(2026, 11, 1, 15, 0, tzinfo=timezone.utc))   # 08:00 MST
            t_nov_noon = dt_to_utc_ms(datetime(2026, 11, 1, 19, 0, tzinfo=timezone.utc))   # 12:00 MST
            wx_rows.extend([
                WeatherRow("a", t_oct_noon, 74.0, 25.0),
                WeatherRow("b", t_oct_noon, 58.0, 35.0),
                WeatherRow("a", t_nov_dawn, 44.0, 58.0),
                WeatherRow("b", t_nov_dawn, 38.5, 50.0),
                WeatherRow("a", t_nov_noon, 79.0, 22.0),
                WeatherRow("b", t_nov_noon, 60.0, 32.0),
            ])
            write_weather_slice_rows(tdir / "weather" / "weather_samples.csv", wx_rows)

            write_biometrics_slices_dir(
                tdir / "biometrics",
                [BioStepRow(t_oct_noon, t_oct_noon + 600_000, "garmin_watch", 1100)],
                [],
                [],
                [],
            )

            cfg = load_config(root / "config.yml", trip="2026-10-31_dst-span", require_trip=True)
            self.assertEqual(cfg.trip.tz_label_for_dates(["2026-10-31", "2026-11-01"]), "MDT/MST")

            wx_rep = analyze_trip_weather(cfg)
            bio_rep = analyze_trip_biometrics(cfg)
            self.assertIsNotNone(wx_rep)
            self.assertIsNotNone(bio_rep)
            if wx_rep is not None and bio_rep is not None:
                self.assertEqual(wx_rep.tz_label, "MDT/MST")
                self.assertEqual(bio_rep.tz_label, "MDT/MST")
                md = format_weather_log_markdown(wx_rep)
                self.assertIn("2026-10-31 (12:00 MDT):", md)
                self.assertIn("2026-11-01 (12:00 MST):", md)
                self.assertIn("at `08:00 MST`.", md)

                cue = slice_unit_weather_metrics(
                    wx_rep,
                    "2026-11-01",
                    datetime(2026, 11, 1, 14, 45, tzinfo=timezone.utc).timestamp(),
                    datetime(2026, 11, 1, 15, 30, tzinfo=timezone.utc).timestamp(),
                )
                self.assertIsNotNone(cue)
                if cue is not None:
                    self.assertIn("08:00 MST", str(cue["post_dawn_note"]))

        # Explicit label without '/' is preserved verbatim by event_tz_label
        denver = ZoneInfo("America/Denver")
        nov_dt = datetime(2026, 11, 1, 12, 0, tzinfo=denver)
        self.assertEqual(event_tz_label(nov_dt, "CUSTOM"), "CUSTOM")
        self.assertEqual(event_tz_label(nov_dt, "MDT/MST"), "MST")

    def test_layer0_and_layer1_shared_primitives_and_template_parity(self) -> None:
        """Verify Mercator<->px round-trip, elevation formatting, YAML mapping/float helpers, and starter templates."""
        self.assertEqual(ORS_PROFILE_HIKE, "foot-hiking")
        self.assertEqual(ORS_PROFILE_DRIVE, "driving-car")
        self.assertEqual(TIMELINE_PROFILE_FLY, "flying")
        self.assertEqual(ROUTE_PROFILE_BREADCRUMB, "breadcrumb")
        self.assertEqual(DEM_CACHE_SUBDIR, "3dep_dem")
        self.assertEqual(GNIS_CACHE_SUBDIR, "gnis")
        self.assertIsNotNone(OVERVIEW_MAP_RE.match("Day03_overview_map.jpg"))

        bounds = (-12_500_000.0, -12_480_000.0, 4_300_000.0, 4_315_000.0)
        px, py = mercator_to_px(-12_492_500.0, 4_309_000.0, bounds, 1600, 1200)
        mx, my = px_to_mercator(px, py, bounds, 1600, 1200)
        self.assertAlmostEqual(mx, -12_492_500.0, places=4)
        self.assertAlmostEqual(my, 4_309_000.0, places=4)

        self.assertEqual(format_elevation_range_ft(5100.0, 6420.0), "5,100 → 6,420 ft")
        self.assertEqual(format_elevation_range_ft(5100.0, 5108.0), "5,100 ft")
        self.assertEqual(format_elevation_range_ft(None, 5200.0), "5,200 ft")
        self.assertEqual(format_elevation_range_ft(None, None), "")

        self.assertEqual(coerce_opt_finite_float("42.5"), 42.5)
        self.assertIsNone(coerce_opt_finite_float(True))
        self.assertIsNone(coerce_opt_finite_float(float("nan")))
        self.assertIsNone(coerce_opt_finite_float(float("inf")))
        self.assertIsNone(coerce_opt_finite_float(["bad"]))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad_yml = root / "list.yml"
            bad_yml.write_text("- a\n- b\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_yaml_mapping(bad_yml)
            with self.assertRaises(ValueError):
                load_yaml_mapping(bad_yml, label="Fuel log")

            shutil.copy2(REPO_ROOT / "config.yml", root / "config.yml")
            cfg = load_config(root / "config.yml", require_trip=False)
            overridden = cfg.with_paths(gpx_dir=root / "custom_gpx", output_dir=None)
            self.assertEqual(overridden.paths.gpx_dir, root / "custom_gpx")
            self.assertEqual(overridden.paths.output_dir, cfg.paths.output_dir)
            self.assertIs(cfg.with_paths(gpx_dir=None), cfg)

        # Starter templates must match examples/{user,athlete_profile,food_catalog}.example.yml keys/items
        templates = build_shared_starter_templates()
        ex_user = load_yaml_file(REPO_ROOT / "examples" / "user.example.yml")
        ex_ath = load_yaml_file(REPO_ROOT / "examples" / "athlete_profile.example.yml")
        ex_cat = load_yaml_file(REPO_ROOT / "examples" / "food_catalog.example.yml")

        with tempfile.TemporaryDirectory() as tmp:
            t_root = Path(tmp)
            for name, body in templates.items():
                (t_root / name).write_text(body, encoding="utf-8")
            tpl_user = load_yaml_mapping(t_root / "user.yml")
            tpl_ath = load_yaml_mapping(t_root / "athlete_profile.yml")
            tpl_cat = load_yaml_mapping(t_root / "food_catalog.yml")
            tpl_tzw = load_yaml_mapping(t_root / "timezone_windows.yml")

        self.assertEqual(set(tpl_user.keys()), set(ex_user.keys()))
        self.assertEqual(set(tpl_user["paths"].keys()), set(ex_user["paths"].keys()))
        self.assertEqual(tpl_ath, ex_ath)
        self.assertEqual(tpl_cat, ex_cat)
        self.assertEqual(tpl_tzw, {"timezone_windows": []})

    def test_adapters_exports_no_duplicate_tz_helpers_and_utc_ingest_guard(self) -> None:
        """Verify adapters package exports, zero local _tz_for_naive/_is_fixed_utc_tz_name defs, and UTC+00:00 ingest."""
        self.assertIn("extract_timeline_offset_points", adapters_pkg.__all__)
        self.assertIn("infer_govee_device_id", adapters_pkg.__all__)
        self.assertEqual(infer_govee_device_id(Path("thermo_hygro_tent_2026.zip")), "tent")
        self.assertEqual(extract_timeline_offset_points(Path("/nonexistent/Timeline.json")), [])

        for rel in (
            "src/cairn_log/adapters/govee.py",
            "src/cairn_log/adapters/libreview.py",
            "src/cairn_log/adapters/google_timeline.py",
            "src/cairn_log/core/ingest.py",
        ):
            tree = ast.parse((REPO_ROOT / rel).read_text(encoding="utf-8"), filename=rel)
            fn_names = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
            self.assertNotIn("_tz_for_naive", fn_names, rel)
            self.assertNotIn("_opt_finite_float", fn_names, rel)
            self.assertNotIn("_is_fixed_utc_tz_name", fn_names, rel)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy2(REPO_ROOT / "config.yml", root / "config.yml")
            (root / "shared").mkdir()
            (root / "shared" / "user.yml").write_text(
                'weather:\n  export_timezone: "UTC+00:00"\n',
                encoding="utf-8",
            )
            (root / "shared" / "Timeline.json").write_text(
                json.dumps({
                    "semanticSegments": [{
                        "startTime": "2026-08-10T00:00:00-06:00",
                        "endTime": "2026-08-11T00:00:00-06:00",
                    }]
                }),
                encoding="utf-8",
            )
            csv_p = root / "thermo_hygro_a.csv"
            csv_p.write_text(
                "Timestamp,Temperature_Fahrenheit,Relative_Humidity\n"
                "2026-08-10 12:00:00,65.0,40.0\n",
                encoding="utf-8",
            )
            cfg = load_config(root / "config.yml", require_trip=False)
            summary = ingest_telemetry_sources(cfg, sources=[csv_p], dry_run=True)
            self.assertEqual(summary.imported_count, 1)
            # Fixed UTC+00:00 weather export_timezone must not auto-shift timestamps by -06:00 Timeline offset
            from cairn_log.adapters import parse_govee_csv_file
            from cairn_log.core.tz_history import resolve_combined_tz_windows

            wx_wins, _ = resolve_combined_tz_windows(
                cfg,
                base_tz=cfg.weather.export_tz,
                config_specs=(),
                include_auto_timeline=not is_utc_timezone_name(cfg.weather.export_timezone),
            )
            self.assertEqual(wx_wins, [])
            parsed = parse_govee_csv_file(csv_p, export_tz=cfg.weather.export_tz, timezone_windows=wx_wins)
            self.assertEqual(parsed.rows[0].ts_ms, dt_to_utc_ms(datetime(2026, 8, 10, 12, 0, tzinfo=timezone.utc)))

    def test_elevation_service_split_routing_constants_and_basemap_catalog_parity(self) -> None:
        """Verify config-free services/elevation.py split, routing constants, and basemap preset/journal parity."""
        ors_loc = len((REPO_ROOT / "src/cairn_log/services/ors_routing.py").read_text(encoding="utf-8").splitlines())
        ele_loc = len((REPO_ROOT / "src/cairn_log/services/elevation.py").read_text(encoding="utf-8").splitlines())
        self.assertLess(ors_loc, 520)
        self.assertLess(ele_loc, 260)

        sig = inspect.signature(enrich_track_elevations)
        self.assertNotIn("options", sig.parameters)
        self.assertIs(services_pkg.enrich_track_elevations, enrich_track_elevations)

        # Verify Timeline activity mapping and leg classification use shared Layer-0 constants
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tl_p = root / "Timeline.json"
            tl_p.write_text(
                json.dumps({
                    "semanticSegments": [
                        {
                            "startTime": "2026-08-10T10:00:00Z",
                            "endTime": "2026-08-10T11:00:00Z",
                            "activity": {"topCandidate": {"type": "HIKING", "probability": "0.95"}},
                        },
                        {
                            "startTime": "2026-08-10T12:00:00Z",
                            "endTime": "2026-08-10T13:00:00Z",
                            "activity": {"topCandidate": {"type": "IN_PASSENGER_VEHICLE", "probability": True}},
                        },
                        {
                            "startTime": "2026-08-10T14:00:00Z",
                            "endTime": "2026-08-10T16:00:00Z",
                            "activity": {"topCandidate": {"type": "FLYING"}},
                        },
                    ]
                }),
                encoding="utf-8",
            )
            tl_res = load_google_timeline(tl_p)
            acts = tl_res.days_by_date["2026-08-10"].activities
            self.assertEqual([a.mapped_profile for a in acts], [ORS_PROFILE_HIKE, ORS_PROFILE_DRIVE, TIMELINE_PROFILE_FLY])
            self.assertAlmostEqual(acts[0].probability or 0.0, 0.95, places=2)
            # Boolean probability in malformed JSON must coerce cleanly to None via coerce_opt_finite_float
            self.assertIsNone(acts[1].probability)

            t0 = datetime(2026, 8, 10, 14, 10, tzinfo=timezone.utc)
            t1 = datetime(2026, 8, 10, 15, 50, tzinfo=timezone.utc)
            sa = PhotoStop(33.43, -112.01, t0, t0)
            sb = PhotoStop(39.86, -104.67, t1, t1)
            prof_fly, _, _ = classify_leg_profile(sa, sb, timeline_activities=acts)
            self.assertEqual(prof_fly, ROUTE_PROFILE_BREADCRUMB)

            # Verify 3-tier elevation enrichment (ors, 3dep+ors, none)
            pts = [
                TrackPointRec(36.06, -112.14, None, t0),
                TrackPointRec(46.57, 7.98, None, t0 + timedelta(minutes=10)),
                TrackPointRec(46.58, 7.99, None, t0 + timedelta(minutes=20)),
                TrackPointRec(46.59, 8.00, None, t0 + timedelta(minutes=30)),
            ]
            fake_ors_resp = {"geometry": [[-112.14, 36.06, 2050.0], [7.98, 46.57, 2150.0]]}
            with (
                patch("cairn_log.services.elevation.fetch_cached_dem_grid", return_value=np.full((8, 8), 6561.67979)),
                patch(
                    "cairn_log.services.elevation.ors_post_json",
                    return_value={"geometry": [[7.98, 46.57, 2150.0], [7.99, 46.58, 2200.0], [8.00, 46.59, 2250.0]]},
                ),
            ):
                mode_used = enrich_track_elevations(
                    pts,
                    api_key="k",
                    offline=False,
                    elevation_source="auto",
                    dem_cache_dir=root / "dem",
                    ors_cache_dir=root / "ors",
                )
            self.assertEqual(mode_used, "3dep+ors")
            self.assertAlmostEqual(pts[0].ele_m or 0.0, 2000.0, places=1)
            self.assertAlmostEqual(pts[1].ele_m or 0.0, 2150.0, places=1)
            self.assertAlmostEqual(pts[3].ele_m or 0.0, 2250.0, places=1)

            pts_ors = [TrackPointRec(46.57, 7.98, None, t0), TrackPointRec(46.58, 7.99, None, t0 + timedelta(minutes=5))]
            with patch("cairn_log.services.elevation.ors_post_json", return_value=fake_ors_resp):
                lbl_ors = enrich_track_elevations(
                    pts_ors,
                    api_key="k",
                    offline=False,
                    elevation_source="ors",
                    ors_cache_dir=root / "ors",
                )
            self.assertEqual(lbl_ors, "ors")
            self.assertEqual(pts_ors[0].ele_m, 2050.0)
            self.assertEqual(enrich_track_elevations(pts_ors, elevation_source="none"), "none")
            self.assertIsNone(pts_ors[0].ele_m)

        # Verify BASEMAP_PRESETS <-> export_journal_basemaps_dict() single-source parity
        j_bm = export_journal_basemaps_dict()
        self.assertEqual(j_bm["Esri.Hybrid"]["layers"][0]["url"], BASEMAP_PRESETS["esri_hybrid"].layers[0].url_template)
        self.assertEqual(j_bm["Esri.Hybrid"]["layers"][0]["maxNativeZoom"], BASEMAP_PRESETS["esri_hybrid"].layers[0].max_native_zoom)
        self.assertEqual(j_bm["Esri.Hybrid"]["layers"][0]["attribution"], BASEMAP_PRESETS["esri_hybrid"].attribution)
        self.assertEqual(j_bm["USGS.USTopo"]["layers"][0]["url"], BASEMAP_PRESETS["usgs_topo"].layers[0].url_template)
        self.assertEqual(j_bm["USGS.USTopo"]["layers"][0]["attribution"], BASEMAP_PRESETS["usgs_topo"].attribution)
        self.assertEqual(j_bm["USGS.USImagery"]["layers"][0]["url"], BASEMAP_PRESETS["usgs_imagery_topo"].layers[0].url_template)
        self.assertEqual(j_bm["OpenTopoMap"]["layers"][0]["maxNativeZoom"], BASEMAP_PRESETS["opentopomap"].layers[0].max_native_zoom)
        self.assertEqual(j_bm["OpenTopoMap"]["layers"][0]["attribution"], BASEMAP_PRESETS["opentopomap"].attribution)
        self.assertEqual(j_bm["Offline.Grid"]["layers"][0]["attribution"], BASEMAP_PRESETS["offline_grid"].attribution)

    def test_synthesized_gpx_v11_header_and_monotonic_utc_clamp(self) -> None:
        """Verify write_synthesized_gpx passes version='1.1' explicitly and clamp_monotonic_utc steps +10 ms."""
        import gpxpy.gpx

        t0 = datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc)
        t_dup = clamp_monotonic_utc(t0, t0)
        self.assertEqual(t_dup, t0 + timedelta(milliseconds=10))
        t_back = clamp_monotonic_utc(t0 - timedelta(seconds=2), t_dup)
        self.assertEqual(t_back, t0 + timedelta(milliseconds=20))

        seen_versions: list[str | None] = []
        orig_to_xml = gpxpy.gpx.GPX.to_xml

        def spy_to_xml(self_gpx: gpxpy.gpx.GPX, version: str | None = None) -> str:
            """Record the explicit GPX schema version passed to GPX.to_xml."""
            seen_versions.append(version)
            return orig_to_xml(self_gpx, version=version)

        with tempfile.TemporaryDirectory() as tmp:
            out_gpx = Path(tmp) / "synth-20260810-synthesized-route.gpx"
            pts = [
                TrackPointRec(36.06, -112.14, 2000.0, t0, 0),
                TrackPointRec(36.07, -112.15, 2020.0, t0 + timedelta(minutes=10), 0),
            ]
            stops = [PhotoStop(36.06, -112.14, t0, t0, 2000.0)]
            with patch.object(gpxpy.gpx.GPX, "to_xml", spy_to_xml):
                write_synthesized_gpx(
                    "2026-08-10", pts, stops, out_gpx, routed_count=0, leg_count=0, mode="breadcrumb"
                )
            self.assertEqual(seen_versions, ["1.1"])
            xml_root = ET.fromstring(out_gpx.read_text(encoding="utf-8"))
            self.assertEqual(xml_root.attrib.get("version"), "1.1")

    def test_undated_intake_mass_and_kcal_parity_plus_strict_fuel_and_slice_coercions(self) -> None:
        """Verify undated trail/camp rations align mass & kcal bins before midnight and reject bool/NaN scalars."""
        self.assertEqual(len(BIO_SLICE_FILENAMES), 4)
        for bad_sweep in ("pack_delta_lb=nan:10:5", "pack_delta_lb=0,inf,5"):
            with self.assertRaises(ValueError):
                parse_sweep_spec(bad_sweep)
        with self.assertRaises(ValueError):
            apply_scenario_overlay({"pack": {"base_weight_lb": 15.0}}, {"pack_weight_lb": True})
        with self.assertRaises(ValueError):
            apply_scenario_overlay({"pack": {"base_weight_lb": 15.0}}, {"intake_scale": float("nan")})

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy2(REPO_ROOT / "config.yml", root / "config.yml")
            tdir = root / "trips" / "2026-08-10_late-camp"
            (tdir / "gpx").mkdir(parents=True)
            (tdir / "biometrics").mkdir(parents=True)
            (tdir / "trip.yml").write_text('trip:\n  timezone: "UTC"\n', encoding="utf-8")

            # Hike runs 08:00 -> 23:30 UTC (30 min before local midnight)
            write_synthetic_gpx(
                tdir / "gpx" / "2026-08-10.gpx",
                datetime(2026, 8, 10, 8, 0, tzinfo=timezone.utc),
                [(36.06, -112.14, 2000.0), (36.10, -112.10, 2100.0)],
                step_minutes=930.0,
            )
            (tdir / "fuel_log.yml").write_text(
                "pack:\n  base_weight_lb: 15.0\n  initial_water_l: 0.0\n"
                "days:\n"
                '  "2026-08-10":\n'
                "    intake:\n"
                '      - label: "Off-pack trail snack"\n        phase: "trail"\n        carried: false\n        kcal: 200\n'
                '      - label: "Carried trail bar"\n        phase: "trail"\n        carried: true\n'
                "        gross_g: 453.59237\n        net_g: 453.59237\n        kcal: 400\n"
                '      - label: "Late camp dinner"\n        phase: "camp"\n        carried: true\n'
                "        gross_g: 453.59237\n        net_g: 453.59237\n        kcal: 800\n",
                encoding="utf-8",
            )
            cfg = load_config(root / "config.yml", trip="2026-08-10_late-camp", require_trip=True)
            rep = analyze_trip_energy(cfg)
            self.assertIsNotNone(rep)
            if rep is not None:
                d0 = rep.days[0]
                self.assertEqual(d0.intake_kcal, 1400.0)
                # Both 1.0 lb carried rations (trail bar + 23:30 camp dinner) must be consumed before midnight!
                self.assertEqual(d0.food_end_lb, 0.0)
                # At 17:00 UTC (before the 18:20 UTC carried trail bar slot), carried food must still be 2.0 lb
                self.assertEqual(
                    rep.evaluate_pack_at(datetime(2026, 8, 10, 17, 0, tzinfo=timezone.utc).timestamp()).food_rem_lb,
                    2.0,
                )
                bar_bins = [h.hour_local.strftime("%H:%M") for h in rep.hourly_rows if abs(h.intake_kcal - 400.0) < 1e-3]
                self.assertEqual(bar_bins, ["18:00"])

            # Strict fuel_log scalar & mapping validation parity across energy and scenario
            for bad_fuel in (
                "pack:\n  base_weight_lb: true\ndays: {}\n",
                "pack:\n  initial_water_l: .nan\ndays: {}\n",
                "- not\n- a\n- mapping\n",
            ):
                (tdir / "fuel_log.yml").write_text(bad_fuel, encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_fuel_log_model(cfg)
                with self.assertRaises(ValueError):
                    run_scenario_comparison(cfg)
                c_err, _, _ = run_cli_quiet(["energy", "--config", str(root / "config.yml"), "--no-chart"])
                self.assertEqual(c_err, 2)

            # NaN/Inf in optional biometrics_activities.csv float/int columns must sanitize to None
            (tdir / "biometrics" / "biometrics_activities.csv").write_text(
                "Activity_ID,Source,Start_UTC,End_UTC,Distance_m,Active_kcal\n"
                "act1,garmin_watch,2026-08-10T15:00:00Z,2026-08-10T16:00:00Z,nan,inf\n",
                encoding="utf-8",
            )
            loaded = load_biometrics_slices_dir(tdir / "biometrics")
            self.assertIsNotNone(loaded)
            if loaded is not None:
                self.assertIsNone(loaded[3][0].distance_m)
                self.assertIsNone(loaded[3][0].active_kcal)

    def test_energy_scenario_and_sweep_day_and_all_scoping_parity(self) -> None:
        """Verify cairn energy scenario and sweep honor --day and --all/--all-days without flag collisions."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy2(REPO_ROOT / "config.yml", root / "config.yml")
            tdir = root / "trips" / "2026-10-31_two-day"
            (tdir / "gpx").mkdir(parents=True)
            (tdir / "trip.yml").write_text(
                'trip:\n  timezone: "America/Denver"\n  default_days: ["1"]\n',
                encoding="utf-8",
            )
            write_synthetic_gpx(
                tdir / "gpx" / "2026-10-31.gpx",
                datetime(2026, 10, 31, 16, 0, tzinfo=timezone.utc),
                [(36.06, -112.14, 2000.0), (36.08, -112.12, 2100.0)],
            )
            write_synthetic_gpx(
                tdir / "gpx" / "2026-11-01.gpx",
                datetime(2026, 11, 1, 17, 0, tzinfo=timezone.utc),
                [(36.08, -112.12, 2100.0), (36.13, -112.07, 2400.0)],
            )
            (tdir / "fuel_log.yml").write_text(
                "pack:\n  base_weight_lb: 20.0\ndays: {}\n"
                "scenarios:\n  light:\n    label: Ultralight\n    pack:\n      base_weight_lb: 12.0\n",
                encoding="utf-8",
            )
            cfg = load_config(root / "config.yml", trip="2026-10-31_two-day", require_trip=True)
            rep_all = analyze_trip_energy(cfg)
            self.assertIsNotNone(rep_all)
            if rep_all is not None:
                self.assertEqual(rep_all.tz_label, "MDT/MST")

            run_cli_quiet(["energy", "--config", str(root / "config.yml"), "--day", "2", "--no-chart"])
            m_d2 = re.search(r"TDEE \*\*([\d,]+) kcal\*\*", (tdir / "output" / "_energy_log.md").read_text())
            run_cli_quiet(["energy", "--config", str(root / "config.yml"), "--all", "--no-chart"])
            m_all = re.search(r"TDEE \*\*([\d,]+) kcal\*\*", (tdir / "output" / "_energy_log.md").read_text())
            self.assertIsNotNone(m_d2)
            self.assertIsNotNone(m_all)
            td_d2 = m_d2.group(1) if m_d2 else ""
            td_all = m_all.group(1) if m_all else ""
            self.assertNotEqual(td_d2, td_all)

            # Both `energy --all sweep` and `energy sweep --all` must evaluate all days (matching td_all)
            for sw_argv in (
                ["energy", "--config", str(root / "config.yml"), "--all", "sweep", "--param", "pack_delta_lb=-5:5:5", "--no-chart"],
                ["energy", "sweep", "--config", str(root / "config.yml"), "--all", "--param", "pack_delta_lb=-5:5:5", "--no-chart"],
            ):
                c_sw, _, e_sw = run_cli_quiet(sw_argv)
                self.assertEqual(c_sw, 0, e_sw)
                sw_txt = (tdir / "output" / "_energy_sweep_pack_delta_lb.md").read_text()
                self.assertIn(f"TDEE **{td_all} kcal**", sw_txt)

            # `energy sweep --day 2` and `energy scenario --all --day 2` must evaluate Day 2 (matching td_d2)
            c_sw2, _, e_sw2 = run_cli_quiet([
                "energy", "sweep", "--config", str(root / "config.yml"),
                "--day", "2", "--param", "pack_delta_lb=-5:5:5", "--no-chart",
            ])
            self.assertEqual(c_sw2, 0, e_sw2)
            self.assertIn(f"TDEE **{td_d2} kcal**", (tdir / "output" / "_energy_sweep_pack_delta_lb.md").read_text())

            c_sc2, _, e_sc2 = run_cli_quiet([
                "energy", "scenario", "--config", str(root / "config.yml"),
                "--all", "--day", "2", "--no-chart",
            ])
            self.assertEqual(c_sc2, 0, e_sc2)
            sc_txt = (tdir / "output" / "_energy_scenarios.md").read_text()
            self.assertIn("Ultralight", sc_txt)
            self.assertIn(f"| {td_d2} |", sc_txt)

            # Contradictory --day + --all/--all-days exits cleanly with code 2
            c_bad1, _, _ = run_cli_quiet([
                "energy", "sweep", "--config", str(root / "config.yml"),
                "--day", "1", "--all", "--param", "pack_delta_lb=-5:5:5",
            ])
            c_bad2, _, _ = run_cli_quiet([
                "energy", "scenario", "--config", str(root / "config.yml"),
                "--day", "1", "--all-days", "--all",
            ])
            self.assertEqual((c_bad1, c_bad2), (2, 2))


if __name__ == "__main__":
    unittest.main()
