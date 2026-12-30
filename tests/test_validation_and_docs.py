"""
cairn-log :: Authored Schema Validation, Read-Only FS & Prompt Ratchet Tests
============================================================================

Verifies strict validation across ``descriptions/``, ``field_notes.md``,
``fuel_log.yml``, and ``waypoints.csv``, read-only NAS ``output/`` copy/rebuild
handling, ``cairn tag --strict``, and ``cairn status`` context diagnostics.
"""

from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from tests.helpers import REPO_ROOT, ensure_gpxpy_available, make_geotagged_jpg, run_cli_quiet, write_synthetic_gpx

from cairn_log.config import load_config
from cairn_log.core.bearings import parse_caption_bearings
from cairn_log.core.descriptions import (
    bundle_descriptions_text,
    parse_description_file,
    unbundle_descriptions_text,
    validate_unbundled_description_entry,
    validate_unit_description,
)
from cairn_log.core.summaries import (
    bundle_existing_summaries_text,
    parse_day_summary_file,
    parse_trip_summary_file,
    unbundle_summaries_text,
    validate_day_summary,
    validate_trip_summary,
    validate_unbundled_summary_entry,
)
from cairn_log.core.energy_scenarios import run_scenario_comparison
from cairn_log.core.field_notes import load_field_notes, resolve_day_field_notes
from cairn_log.core.gpx_alignment import load_optional_waypoints
from cairn_log.core.pack_state import PackStateTimeline, load_fuel_log_model
from cairn_log.domain.fs_io import copy_writable, rmtree_force, unlink_force
from cairn_log.domain.geo import G_PER_LB

ensure_gpxpy_available()


class TestValidationReadonlyAndPrompts(unittest.TestCase):
    """Tests for authored file validation, read-only output handling, and status reporting."""

    def test_readonly_master_photos_copy_writable_and_units_force_rebuild(self) -> None:
        """Verify read-only master files copy as writable into output/ and survive --force rebuilds."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            copy_writable(REPO_ROOT / "config.yml", root / "config.yml")
            nas_photos = root / "nas_readonly"
            nas_photos.mkdir()

            p1 = nas_photos / "20260815_090000.jpg"
            p2 = nas_photos / "20260815_091500.jpg"
            make_geotagged_jpg(p1, "2026:08:15 09:00:00", 37.800, -107.670, tz_offset="+00:00")
            make_geotagged_jpg(p2, "2026:08:15 09:15:00", 37.805, -107.665, tz_offset="+00:00")
            os.chmod(p1, stat.S_IREAD)
            os.chmod(p2, stat.S_IREAD)

            try:
                rc_i, _, err_i = run_cli_quiet([
                    "init", "2026-08-15-ro", "--config", str(root / "config.yml"),
                    "--source-folder", str(nas_photos),
                ])
                self.assertEqual(rc_i, 0, err_i)
                tdir = root / "trips" / "2026-08-15-ro"
                write_synthetic_gpx(
                    tdir / "gpx" / "2026-08-15.gpx",
                    datetime(2026, 8, 15, 8, 45, tzinfo=timezone.utc),
                    [(37.800, -107.670, 2900.0), (37.810, -107.660, 2980.0)],
                    step_minutes=30.0,
                )

                rc_u1, _, err_u1 = run_cli_quiet(["units", "--config", str(root / "config.yml"), "--all"])
                self.assertEqual(rc_u1, 0, err_u1)

                copied_1 = tdir / "output" / "2026-08-15" / "Day01_01" / "20260815_090000.jpg"
                self.assertTrue(copied_1.is_file())
                self.assertTrue(bool(copied_1.stat().st_mode & stat.S_IWRITE))
                self.assertFalse(bool(p1.stat().st_mode & stat.S_IWRITE))

                os.chmod(copied_1, stat.S_IREAD)
                rc_u2, _, err_u2 = run_cli_quiet(["units", "--config", str(root / "config.yml"), "--all", "--force"])
                self.assertEqual(rc_u2, 0, err_u2)
                self.assertTrue(bool(copied_1.stat().st_mode & stat.S_IWRITE))

                ro_tree = root / "ro_sub"
                ro_tree.mkdir()
                ro_f = ro_tree / "locked.txt"
                ro_f.write_text("x", encoding="utf-8")
                os.chmod(ro_f, stat.S_IREAD)
                unlink_force(ro_f)
                self.assertFalse(ro_f.exists())
                ro_f2 = ro_tree / "locked2.txt"
                ro_f2.write_text("y", encoding="utf-8")
                os.chmod(ro_f2, stat.S_IREAD)
                rmtree_force(ro_tree)
                self.assertFalse(ro_tree.exists())
            finally:
                os.chmod(p1, stat.S_IREAD | stat.S_IWRITE)
                os.chmod(p2, stat.S_IREAD | stat.S_IWRITE)

    def test_waypoints_header_aliases_field_notes_comments_ampm_and_status(self) -> None:
        """Verify Waypoint_Name header parsing, field_notes HTML comment stripping, 12h AM/PM, and status warnings."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            copy_writable(REPO_ROOT / "config.yml", root / "config.yml")
            rc_i, _, _ = run_cli_quiet(["init", "2026-08_ctx", "--config", str(root / "config.yml")])
            self.assertEqual(rc_i, 0)
            tdir = root / "trips" / "2026-08_ctx"

            wpt_p = tdir / "waypoints.csv"
            wpt_p.write_text(
                "Latitude,Longitude,Waypoint_Name\n"
                "36.060694,-112.212096,Rim Trailhead\n"
                "36.059978,-112.222060,Upper Spring\n",
                encoding="utf-8",
            )
            warns: list[str] = []
            wpts = load_optional_waypoints(wpt_p, warnings_out=warns)
            self.assertEqual(warns, [])
            self.assertEqual([w["name"] for w in wpts], ["Rim Trailhead", "Upper Spring"])

            fn_p = tdir / "field_notes.md"
            fn_p.write_text(
                "## Trip\n"
                "<!--\n- Commented bullet inside Trip section must never leak!\n-->\n"
                "- Public gear observation.\n"
                "## Unrecognized Section Title\n"
                "- Orphaned bullet under invalid heading.\n"
                "## 2026-08-10 — Day 1: Trailhead to Basin\n"
                "<!--\n- [private] Commented bullet inside date section\n-->\n"
                "- [2:45 PM | retro] Afternoon thunderstorm over ridge.\n"
                "- [NONEXISTENT.jpg | retro] Unmatched photo note.\n",
                encoding="utf-8",
            )
            book = load_field_notes(fn_p)
            self.assertEqual([n.text for n in book.trip_notes], ["Public gear observation."])
            self.assertEqual(book.skipped_headings, ("Unrecognized Section Title",))
            d_notes = book.by_date["2026-08-10"]
            self.assertEqual(len(d_notes), 2)
            self.assertEqual(d_notes[0].time_hhmm, "2:45 PM")
            self.assertEqual(d_notes[0].tags, ("retro",))

            res = resolve_day_field_notes(
                book,
                "2026-08-10",
                [{
                    "unit_id": "Day01_01",
                    "ts_start": datetime(2026, 8, 10, 14, 0, tzinfo=timezone.utc).timestamp(),
                    "ts_end": datetime(2026, 8, 10, 15, 0, tzinfo=timezone.utc).timestamp(),
                    "items": [{"filename": "REAL.jpg", "ts": datetime(2026, 8, 10, 14, 30, tzinfo=timezone.utc).timestamp()}],
                }],
                None,
                timezone.utc,
            )
            self.assertEqual(len(res.unit_notes.get("Day01_01", [])), 1)
            self.assertEqual(res.unmatched_filenames, ["NONEXISTENT.jpg"])

            rc_st, out_st, _ = run_cli_quiet(["status", "--config", str(root / "config.yml"), "--trip", "2026-08_ctx"])
            self.assertEqual(rc_st, 0)
            self.assertIn("context files : field_notes=3 note(s) (0 private), waypoints=2 landmark(s)", out_st)
            self.assertIn("ignored unrecognized section heading '## Unrecognized Section Title'", out_st)

            wpt_p.write_text("col_a,col_b\n1,2\n", encoding="utf-8")
            _, out_bad_wpt, _ = run_cli_quiet(["status", "--config", str(root / "config.yml"), "--trip", "2026-08_ctx"])
            self.assertIn("unrecognized CSV header", out_bad_wpt)

    def test_fuel_log_strict_schema_stove_fuel_and_camp_drink_rate(self) -> None:
        """Verify fuel_log.yml rejects unknown keys/bad events while honoring stove_fuel_start_g and drink_l_per_hr_camp."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            copy_writable(REPO_ROOT / "config.yml", root / "config.yml")
            run_cli_quiet(["init", "2026-08_fuel-strict", "--config", str(root / "config.yml")])
            tdir = root / "trips" / "2026-08_fuel-strict"
            cfg = load_config(root / "config.yml", trip="2026-08_fuel-strict", require_trip=True)

            (tdir / "fuel_log.yml").write_text(
                "schema_version: 1\n"
                "pack:\n"
                "  base_weight_lb: 14.0\n"
                "  food_container_lb: 1.0\n"
                "  stove_fuel_start_g: 226.796185\n"
                "  initial_water_l: 3.0\n"
                "  drink_l_per_hr_trail: 0.5\n"
                "  drink_l_per_hr_camp: 0.1\n"
                "days:\n"
                '  "2026-08-10":\n'
                '    notes: "High pass day"\n'
                "    water:\n"
                '      - time: "20:00"\n'
                '        location: "Basin Camp"\n'
                "        refill_to_l: 3.0\n"
                '        note: "Evening top-off"\n'
                "    intake:\n"
                '      - label: "Trail Snack"\n'
                "        kcal: 450\n",
                encoding="utf-8",
            )
            fm = load_fuel_log_model(cfg)
            self.assertIsNotNone(fm)
            if fm is not None:
                t0 = datetime(2026, 8, 10, 8, 0, tzinfo=timezone.utc)
                trks = {"2026-08-10": {"points": [{"ts": t0.timestamp()}, {"ts": (t0.timestamp() + 4 * 3600.0)}]}}
                pst = PackStateTimeline(fm, trks, timezone.utc)
                snap0 = pst.evaluate_at(t0.timestamp())
                self.assertAlmostEqual(snap0.base_weight_lb, 14.0 + 1.0 + (226.796185 / G_PER_LB), places=3)
                before_refill = pst.evaluate_at(datetime(2026, 8, 10, 19, 59, 59, tzinfo=timezone.utc).timestamp()).water_l
                self.assertAlmostEqual(before_refill, 0.2, delta=0.01)

            for invalid_yaml in (
                "pack:\n  unknown_pack_key: 1.0\ndays: {}\n",
                "unknown_top: 1\npack:\n  base_weight_lb: 15.0\n",
                'days:\n  "2026-02-30":\n    intake: []\n',
                'days:\n  "2026-08-10":\n    water:\n      - location: "NoTime"\n        remaining_l: 1.0\n',
                'days:\n  "2026-08-10":\n    pack_events:\n      - kind: "trash_drop"\n        delta_lb: -0.5\n',
                'days:\n  "2026-08-10":\n    intake:\n      - label: "Missing Kcal And Item"\n',
                'pack:\n  base_weight_lb: 15.0\nscenarios:\n  bad:\n    bogus_key: 1\n',
            ):
                (tdir / "fuel_log.yml").write_text(invalid_yaml, encoding="utf-8")
                with self.assertRaises(ValueError, msg=f"Expected ValueError for:\n{invalid_yaml}"):
                    load_fuel_log_model(cfg)
                with self.assertRaises(ValueError):
                    run_scenario_comparison(cfg, compare_all=True)

    def test_malformed_media_lines_title_bytes_trip_summary_and_tag_strict(self) -> None:
        """Verify wrapped/malformed ## Media detection, 64-byte title check, trip_summary check, and tag --strict."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            copy_writable(REPO_ROOT / "config.yml", root / "config.yml")
            tdir = root / "trips" / "2026-08-10_strict"
            u1_dir = tdir / "output" / "2026-08-10" / "Day01_01"
            u2_dir = tdir / "output" / "2026-08-10" / "Day01_02"
            maps_dir = tdir / "output" / "2026-08-10" / "_maps"
            desc_sub = tdir / "descriptions" / "2026-08-10"
            for d in (u1_dir, u2_dir, maps_dir, desc_sub):
                d.mkdir(parents=True)

            (tdir / "trip.yml").write_text('trip:\n  timezone: "UTC"\n', encoding="utf-8")
            (u1_dir / "IMG_01.jpg").write_bytes(b"jpg1")
            (u2_dir / "IMG_02.jpg").write_bytes(b"jpg2")
            (maps_dir / "Day01_overview_map.jpg").write_bytes(b"ov")

            bad_md = desc_sub / "Day01_01_descriptions.md"
            bad_md.write_text(
                "---\nunit: Day01_01\ndate: 2026-08-10\ntitle: Short Title\n---\n\n"
                "## Story\nGood prose.\n\n## Media\n"
                "- **#01** (`IMG_01.jpg`): First half of caption\n"
                "  accidentally wrapped onto a second line.\n",
                encoding="utf-8",
            )
            parsed_bad = parse_description_file(bad_md)
            errs, _ = validate_unit_description(parsed_bad, disk_filenames=["IMG_01.jpg"])
            self.assertTrue(any("Malformed or multi-line ## Media entry" in e for e in errs), errs)

            long_title = "A" * 70
            bad_md.write_text(
                f"---\nunit: Day01_01\ndate: 2026-08-10\ntitle: {long_title}\nexpected_count: 1\n---\n\n"
                "## Story\nGood prose.\n\n## Media\n- **#01** (`IMG_01.jpg`): Clean single-line caption.\n",
                encoding="utf-8",
            )
            (tdir / "descriptions" / "trip_summary.md").write_text(
                "---\ntrip: 2026-08-10_strict\ntitle: Trip Title\ndays: 1\n---\n\n## Intro\nOpening arc.\n",
                encoding="utf-8",
            )

            rc_def, out_def, _ = run_cli_quiet(["tag", "--config", str(root / "config.yml"), "--validate-only"])
            self.assertEqual(rc_def, 0, out_def)
            self.assertIn("[WARN] Day01_01: Frontmatter 'title' (70 UTF-8 bytes) exceeds 64-byte", out_def)
            self.assertIn("[WARN] Day01_02: missing description Markdown", out_def)
            self.assertIn("[WARN] Day01: missing Day01_summary.md", out_def)
            self.assertIn("[WARN] trip_summary.md: Missing or empty '## Outro'", out_def)

            rc_str, out_str, _ = run_cli_quiet(["tag", "--config", str(root / "config.yml"), "--validate-only", "--strict"])
            self.assertEqual(rc_str, 1, out_str)
            self.assertIn("[ERROR] Day01_01: Frontmatter 'title' (70 UTF-8 bytes)", out_str)
            self.assertIn("[ERROR] Day01_02: missing description Markdown", out_str)
            self.assertIn("[ERROR] Day01: missing Day01_summary.md", out_str)
            self.assertIn("[ERROR] trip_summary.md: Missing or empty '## Outro'", out_str)

            bad_md.write_text(
                "---\nunit: Day01_01\ndate: 2026-08-10\ntitle: Clean Title\nexpected_count: 1\n---\n\n"
                "## Story\nGood prose.\n\n## Media\n- **#01** (`IMG_01.jpg`): Clean single-line caption.\n",
                encoding="utf-8",
            )
            (desc_sub / "Day01_02_descriptions.md").write_text(
                "---\nunit: Day01_02\ndate: 2026-08-10\ntitle: Second Unit\nexpected_count: 1\n---\n\n"
                "## Story\nSecond prose.\n\n## Media\n- **#01** (`IMG_02.jpg`): Second single-line caption.\n",
                encoding="utf-8",
            )
            (desc_sub / "Day01_summary.md").write_text(
                "---\nday: Day01\ndate: 2026-08-10\ntitle: Day One Arc\n---\n\n## Summary\nFull day chapter.\n",
                encoding="utf-8",
            )
            (tdir / "descriptions" / "trip_summary.md").write_text(
                "---\ntrip: 2026-08-10_strict\ntitle: Trip Title\ndays: 1\n---\n\n## Intro\nOpen.\n\n## Outro\nClose.\n",
                encoding="utf-8",
            )
            os.chmod(u1_dir / "IMG_01.jpg", stat.S_IREAD)
            try:
                with (
                    patch("cairn_log.pipeline.tagger.resolve_exiftool_binary", return_value=Path("/usr/bin/exiftool")),
                    patch("cairn_log.pipeline.tagger.run_exiftool_batch", return_value="3 image files updated"),
                ):
                    rc_ok, out_ok, err_ok = run_cli_quiet(["tag", "--config", str(root / "config.yml"), "--strict"])
                self.assertEqual(rc_ok, 0, out_ok + err_ok)
                self.assertTrue(bool((u1_dir / "IMG_01.jpg").stat().st_mode & stat.S_IWRITE))
            finally:
                os.chmod(u1_dir / "IMG_01.jpg", stat.S_IREAD | stat.S_IWRITE)

    def test_narrative_example_templates_pass_strict_validation_bearings_and_bundling(self) -> None:
        """Verify Day01_01_descriptions, Day01_summary, and trip_summary example templates pass strict checks."""
        with tempfile.TemporaryDirectory() as tmp:
            desc_root = Path(tmp) / "descriptions"
            day_dir = desc_root / "2026-08-10"
            day_dir.mkdir(parents=True)

            u_dst = copy_writable(REPO_ROOT / "examples" / "Day01_01_descriptions.example.md", day_dir / "Day01_01_descriptions.md")
            d_dst = copy_writable(REPO_ROOT / "examples" / "Day01_summary.example.md", day_dir / "Day01_summary.md")
            t_dst = copy_writable(REPO_ROOT / "examples" / "trip_summary.example.md", desc_root / "trip_summary.md")

            u_obj = parse_description_file(u_dst)
            disk_fns = [entry.filename for entry in u_obj.media_entries]
            self.assertEqual(len(disk_fns), 5)
            u_errs, u_warns = validate_unit_description(
                u_obj, disk_filenames=disk_fns, expected_date="2026-08-10", strict=True
            )
            self.assertEqual((u_errs, u_warns), ([], []))

            # Verify Tier 2 caption bearings (single direction + panoramic sweep) parse cleanly from example captions
            b1 = parse_caption_bearings(u_obj.media_entries[0].description)
            b2 = parse_caption_bearings(u_obj.media_entries[1].description)
            self.assertEqual(len(b1), 1)
            self.assertAlmostEqual(b1[0].bearing_deg, 45.0, places=1)
            self.assertEqual(len(b2), 1)
            self.assertGreater(b2[0].sweep_deg, 36.0)

            d_obj = parse_day_summary_file(d_dst)
            d_errs, d_warns = validate_day_summary(d_obj, expected_date="2026-08-10", strict=True)
            self.assertEqual((d_errs, d_warns), ([], []))

            t_obj = parse_trip_summary_file(t_dst)
            self.assertIsNotNone(t_obj)
            if t_obj is not None:
                t_errs, t_warns = validate_trip_summary(t_obj, strict=True)
                self.assertEqual((t_errs, t_warns), ([], []))

            # Verify bundle/unbundle round-trips on both unit and summary example templates
            u_bundle = bundle_descriptions_text([u_dst], desc_root)
            for rel_p, body in unbundle_descriptions_text(u_bundle):
                validate_unbundled_description_entry(rel_p, body)
            s_bundle, s_files = bundle_existing_summaries_text(desc_root)
            self.assertEqual(len(s_files), 2)
            for rel_p, body in unbundle_summaries_text(s_bundle):
                validate_unbundled_summary_entry(rel_p, body)

    def test_all_twelve_example_files_document_canonical_destinations_in_file_and_across_docs(self) -> None:
        """Verify every examples/* file documents its destination path in-file and across README.md and docs/."""
        expected_destinations = {
            "user.example.yml": "shared/user.yml",
            "athlete_profile.example.yml": "shared/athlete_profile.yml",
            "food_catalog.example.yml": "shared/food_catalog.yml",
            "timezone_windows.example.yml": "shared/timezone_windows.yml",
            "trip.example.yml": "trips/<slug>/trip.yml",
            "sources.example.yml": "trips/<slug>/sources.yml",
            "fuel_log.example.yml": "trips/<slug>/fuel_log.yml",
            "field_notes.example.md": "trips/<slug>/field_notes.md",
            "waypoints.example.csv": "trips/<slug>/waypoints.csv",
            "Day01_01_descriptions.example.md": "trips/<slug>/descriptions/<YYYY-MM-DD>/DayXX_YY_descriptions.md",
            "Day01_summary.example.md": "trips/<slug>/descriptions/<YYYY-MM-DD>/DayXX_summary.md",
            "trip_summary.example.md": "trips/<slug>/descriptions/trip_summary.md",
        }
        actual_files = {p.name for p in (REPO_ROOT / "examples").iterdir() if p.is_file()}
        self.assertEqual(actual_files, set(expected_destinations.keys()))

        readme_txt = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        cfg_doc_txt = (REPO_ROOT / "docs" / "configuration-and-schemas.md").read_text(encoding="utf-8")
        story_doc_txt = (REPO_ROOT / "docs" / "storytelling-workflow.md").read_text(encoding="utf-8")
        tele_doc_txt = (REPO_ROOT / "docs" / "telemetry-and-energy.md").read_text(encoding="utf-8")

        for ex_name, dest_path in sorted(expected_destinations.items()):
            ex_path = REPO_ROOT / "examples" / ex_name
            header_preview = "\n".join(ex_path.read_text(encoding="utf-8").splitlines()[:6])
            self.assertIn(
                dest_path,
                header_preview,
                f"examples/{ex_name} must document its canonical destination '{dest_path}' in its opening header",
            )
            self.assertIn(
                f"[`examples/{ex_name}`](examples/{ex_name}) -> `{dest_path}`",
                readme_txt,
                f"README.md missing canonical mapping for examples/{ex_name}",
            )
            self.assertIn(
                f"[`examples/{ex_name}`](../examples/{ex_name})",
                cfg_doc_txt,
                f"docs/configuration-and-schemas.md missing linked template examples/{ex_name}",
            )
            self.assertIn(
                f"`{dest_path}`",
                cfg_doc_txt,
                f"docs/configuration-and-schemas.md missing destination `{dest_path}` for {ex_name}",
            )

        for story_ex in (
            "trip.example.yml",
            "sources.example.yml",
            "fuel_log.example.yml",
            "field_notes.example.md",
            "waypoints.example.csv",
            "Day01_01_descriptions.example.md",
            "Day01_summary.example.md",
            "trip_summary.example.md",
        ):
            self.assertIn(f"examples/{story_ex}", story_doc_txt)

        for tele_ex in (
            "user.example.yml",
            "timezone_windows.example.yml",
            "athlete_profile.example.yml",
            "food_catalog.example.yml",
            "fuel_log.example.yml",
        ):
            self.assertIn(f"examples/{tele_ex}", tele_doc_txt)
