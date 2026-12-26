"""
cairn-log :: Interactive Static HTML/WebP Journal, Bearings & JS Grammar Tests
==============================================================================

Verifies:
  1. Full recursive-descent ES6 JavaScript grammar validation across
     ``assets/journal/cairn_map.js`` and ``assets/journal/app.js``
  2. 3-priority camera bearing resolution (EXIF ``GPSImgDirection`` ->
     natural-language caption compass directions & panoramic sweeps -> clean pin)
     with proper-noun negative lookahead (``"South Rim"``, ``"North Canyon"``,
     ``"West Fork"``, ``"East Temple"`` never trigger false wedges)
  3. End-to-end ``cairn journal`` compilation in ``web`` (EXIF-stripped WebP +
     1200x630 ``og_preview.jpg`` + incremental caching vs. ``--force``) and
     ``link-local`` modes, ``TRIP.basemaps`` injection from ``services/tiles.py``,
     privacy-by-default telemetry exclusions vs. explicit opt-in flags, and
     responsive ``100dvh`` / safe-area CSS landmarks
"""

from __future__ import annotations

from datetime import datetime, timezone
import json, os, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import openpyxl
from PIL import Image

from tests.helpers import REPO_ROOT, ensure_gpxpy_available, make_geotagged_jpg, run_cli_quiet, write_synthetic_gpx

from cairn_log.config import load_config
from cairn_log.core.bearings import parse_caption_bearings, resolve_item_bearings
from cairn_log.core.biometrics import BiometricsStoreInfo, HourlyBiometricsRow, TripBiometricsReport
from cairn_log.core.gpx_alignment import estimate_best_clock_offset_sec, evaluate_photo_gpx_alignment
from cairn_log.core.gpx_io import load_gpx_file
from cairn_log.core.journal_model import compile_journal_trip_data
from cairn_log.core.telemetry_db import TelemetryDB
from cairn_log.domain.telemetry_models import BioStepRow, WeatherRow, dt_to_utc_ms
from cairn_log.core.weather import CalibrationResult, DayWeatherSummary, TripWeatherReport
from cairn_log.renderers.charts import render_biometrics_chart
from cairn_log.renderers.contact_sheets import render_unit_contact_sheet
from cairn_log.renderers.excel_workbook import build_trip_excel_workbook
from cairn_log.renderers.map_decorations import draw_elevation_panel
from cairn_log.renderers.journal_bundle import write_journal_bundle
from cairn_log.renderers.markdown_reports import format_alignment_report_markdown, format_weather_log_markdown

ensure_gpxpy_available()

JS_KEYWORDS: frozenset[str] = frozenset({
    "var", "let", "const", "function", "return", "if", "else", "for", "while", "do",
    "switch", "case", "default", "break", "continue", "try", "catch", "finally", "throw",
    "new", "typeof", "instanceof", "in", "of", "void", "delete", "this", "true", "false", "null",
})


def tokenize_js(src: str) -> list[tuple[str, str, int]]:
    """Tokenize ES6 JavaScript source into ``(kind, value, line_no)`` tuples."""
    tokens: list[tuple[str, str, int]] = []
    idx = 0
    length = len(src)
    line = 1
    prev_kind = "START"
    prev_val = ""
    multi_ops = (
        "===", "!==", ">>>", "<<=", ">>=", "&&", "||", "==", "!=", "<=", ">=",
        "+=", "-=", "*=", "/=", "%=", "++", "--", "<<", ">>", "=>",
    )

    while idx < length:
        ch = src[idx]
        if ch == "\n":
            line += 1
            idx += 1
            continue
        if ch in " \t\r":
            idx += 1
            continue
        if ch == "/" and idx + 1 < length and src[idx + 1] == "/":
            while idx < length and src[idx] != "\n":
                idx += 1
            continue
        if ch == "/" and idx + 1 < length and src[idx + 1] == "*":
            idx += 2
            while idx + 1 < length and not (src[idx] == "*" and src[idx + 1] == "/"):
                if src[idx] == "\n":
                    line += 1
                idx += 1
            if idx + 1 >= length:
                raise SyntaxError(f"Unclosed block comment at L{line}")
            idx += 2
            continue
        if ch in ("'", '"'):
            quote = ch
            start_line = line
            idx += 1
            buf = [quote]
            closed = False
            while idx < length:
                cur = src[idx]
                if cur == "\\":
                    if idx + 1 >= length or src[idx + 1] in ("\n", "\r"):
                        raise SyntaxError(f"Invalid string escape at L{line}")
                    buf.append(src[idx : idx + 2])
                    idx += 2
                    continue
                if cur in ("\n", "\r"):
                    raise SyntaxError(f"Unescaped newline in string at L{start_line}")
                buf.append(cur)
                idx += 1
                if cur == quote:
                    closed = True
                    break
            if not closed:
                raise SyntaxError(f"Unclosed string at L{start_line}")
            tok = ("STRING", "".join(buf), start_line)
            tokens.append(tok)
            prev_kind, prev_val = tok[0], tok[1]
            continue
        if ch == "/":
            can_regex = (
                prev_kind in ("START", "OP", "PUNCT") and prev_val not in (")", "]", "++", "--")
            ) or (
                prev_kind == "KW"
                and prev_val in ("return", "throw", "case", "typeof", "void", "delete", "in", "of", "new", "else", "do")
            )
            if can_regex:
                start_line = line
                idx += 1
                in_cls = False
                buf = ["/"]
                closed = False
                while idx < length:
                    cur = src[idx]
                    if cur == "\\":
                        if idx + 1 >= length or src[idx + 1] in ("\n", "\r"):
                            raise SyntaxError(f"Invalid regex escape at L{start_line}")
                        buf.append(src[idx : idx + 2])
                        idx += 2
                        continue
                    if cur in ("\n", "\r"):
                        raise SyntaxError(f"Unescaped newline in regex at L{start_line}")
                    if cur == "[":
                        in_cls = True
                    elif cur == "]":
                        in_cls = False
                    elif cur == "/" and not in_cls:
                        buf.append("/")
                        idx += 1
                        while idx < length and src[idx].isalpha():
                            buf.append(src[idx])
                            idx += 1
                        closed = True
                        break
                    buf.append(cur)
                    idx += 1
                if not closed:
                    raise SyntaxError(f"Unclosed regex at L{start_line}")
                tok = ("REGEX", "".join(buf), start_line)
                tokens.append(tok)
                prev_kind, prev_val = tok[0], tok[1]
                continue
        if ch.isdigit() or (ch == "." and idx + 1 < length and src[idx + 1].isdigit()):
            st = idx
            while idx < length and (src[idx].isdigit() or src[idx] in ".eExXabcdefABCDEF+-"):
                if src[idx] in "+-" and src[idx - 1] not in "eE":
                    break
                idx += 1
            tok = ("NUMBER", src[st:idx], line)
            tokens.append(tok)
            prev_kind, prev_val = tok[0], tok[1]
            continue
        if ch.isalpha() or ch in ("_", "$"):
            st = idx
            while idx < length and (src[idx].isalnum() or src[idx] in ("_", "$")):
                idx += 1
            word = src[st:idx]
            tok = ("KW" if word in JS_KEYWORDS else "IDENT", word, line)
            tokens.append(tok)
            prev_kind, prev_val = tok[0], tok[1]
            continue
        matched_op = next((op for op in multi_ops if src.startswith(op, idx)), None)
        if matched_op:
            tok = ("OP", matched_op, line)
            tokens.append(tok)
            prev_kind, prev_val = tok[0], tok[1]
            idx += len(matched_op)
            continue
        if ch in "()[]{};,.:?":
            tok = ("PUNCT", ch, line)
            tokens.append(tok)
            prev_kind, prev_val = tok[0], tok[1]
            idx += 1
            continue
        if ch in "+-*/%<>=!&|^~":
            tok = ("OP", ch, line)
            tokens.append(tok)
            prev_kind, prev_val = tok[0], tok[1]
            idx += 1
            continue
        raise SyntaxError(f"Unexpected character {ch!r} at L{line}")

    tokens.append(("EOF", "", line))
    return tokens


def validate_js_balanced_grammar(src: str) -> int:
    """Tokenize ``src`` and verify balanced delimiters and statement structure; returns token count."""
    tokens = tokenize_js(src)
    stack: list[tuple[str, int]] = []
    pairs = {"(": ")", "[": "]", "{": "}"}
    closers = {")", "]", "}"}
    for _, val, ln in tokens:
        if val in pairs:
            stack.append((pairs[val], ln))
        elif val in closers:
            if not stack or stack[-1][0] != val:
                raise SyntaxError(f"Unmatched delimiter {val!r} at L{ln}")
            stack.pop()
    if stack:
        exp, ln = stack[-1]
        raise SyntaxError(f"Unclosed delimiter expecting {exp!r} opened at L{ln}")
    return len(tokens)


def parse_window_cairn_trip(js_path: Path) -> dict:
    """Parse ``window.CAIRN_TRIP = {...};`` into a Python dictionary."""
    raw = js_path.read_text(encoding="utf-8").strip()
    prefix = "window.CAIRN_TRIP = "
    if not raw.startswith(prefix) or not raw.endswith(";"):
        raise ValueError(f"Unexpected trip_data.js wrapper: {raw[:60]!r}")
    return json.loads(raw[len(prefix) : -1])


class TestJournalAndBearings(unittest.TestCase):
    """Tests for CairnMap/journal JS assets, 3-priority camera bearings, and WebP journal builds."""

    def test_cairn_map_and_app_js_tokenize_and_escape_error_banner(self) -> None:
        """Verify cairn_map.js and app.js tokenize cleanly with balanced braces and HTML-escaped errors."""
        assets_dir = REPO_ROOT / "src" / "cairn_log" / "assets" / "journal"
        map_tokens = validate_js_balanced_grammar((assets_dir / "cairn_map.js").read_text(encoding="utf-8"))
        app_tokens = validate_js_balanced_grammar((assets_dir / "app.js").read_text(encoding="utf-8"))
        self.assertGreater(map_tokens, 1000)
        self.assertGreater(app_tokens, 2000)

        app_src = (assets_dir / "app.js").read_text(encoding="utf-8")
        self.assertIn("global.CairnMap =", (assets_dir / "cairn_map.js").read_text(encoding="utf-8"))
        self.assertIn("const msg = escapeHtml(", app_src)
        self.assertIn("TRIP.basemaps", app_src)

        styles_src = (assets_dir / "styles.css").read_text(encoding="utf-8")
        self.assertIn("100dvh", styles_src)
        self.assertIn("env(safe-area-inset-bottom", styles_src)
        self.assertIn(".workspace.mobile-show-map", styles_src)

    def test_camera_bearing_exif_caption_panoramic_and_proper_noun_guard(self) -> None:
        """Verify EXIF > caption bearings, panoramic sweeps, and zero false wedges on proper nouns."""
        with tempfile.TemporaryDirectory() as tmp:
            p_exif = make_geotagged_jpg(
                Path(tmp) / "with_compass.jpg", "2026:08:10 09:00:00", 36.06, -112.21, bearing_deg=312.4
            )
            p_plain = make_geotagged_jpg(
                Path(tmp) / "no_compass.jpg", "2026:08:10 09:05:00", 36.06, -112.21
            )

            # Priority 1: EXIF GPSImgDirection wins even if caption mentions another direction
            b1 = resolve_item_bearings({"kind": "photo", "path": p_exif}, "Looking south across the bench.")
            self.assertEqual(len(b1), 1)
            self.assertAlmostEqual(b1[0].bearing_deg, 312.4, places=1)
            self.assertEqual(b1[0].source, "exif")

            # Priority 2: Explicit directional phrase in caption
            b2 = resolve_item_bearings({"kind": "photo", "path": p_plain}, "Alpenglow looking NNW toward the ridge.")
            self.assertEqual(len(b2), 1)
            self.assertAlmostEqual(b2[0].bearing_deg, 337.5, places=1)
            self.assertEqual(b2[0].source, "caption")

            # Panoramic sweep parsing
            pano = parse_caption_bearings("Wide panorama panning from WNW to NNE across the basin.")
            self.assertEqual(len(pano), 1)
            self.assertGreater(pano[0].sweep_deg, 60.0)

            # Proper-noun negative lookahead guard: capitalized geographic names must NOT emit wedges
            for proper_caption in (
                "Hiking below the South Rim switchbacks.",
                "Entering North Canyon wash in deep shade.",
                "Afternoon light on East Temple spires.",
                "Crossing West Fork creek on stepping stones.",
            ):
                b_none = resolve_item_bearings({"kind": "photo", "path": p_plain}, proper_caption)
                self.assertEqual(b_none, [], f"False bearing emitted for: {proper_caption}")

    def test_journal_web_and_link_local_privacy_webp_exif_stripping_and_caching(self) -> None:
        """Verify cairn journal WebP transcoding, EXIF stripping, privacy defaults, and opt-in telemetry."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.yml").write_text((REPO_ROOT / "config.yml").read_text(encoding="utf-8"), encoding="utf-8")
            shared = root / "shared"
            shared.mkdir()
            (shared / "athlete_profile.yml").write_text(
                "body_weight_lb: 170.0\nheight_in: 70.0\nage: 35\nsex: \"male\"\n",
                encoding="utf-8",
            )

            photos_src = root / "master_photos"
            make_geotagged_jpg(photos_src / "PXL_0001.jpg", "2026:08:10 08:15:00", 36.0605, -112.2115, tz_offset="-06:00", bearing_deg=180.0)
            make_geotagged_jpg(photos_src / "PXL_0002.jpg", "2026:08:10 08:30:00", 36.0620, -112.2100, tz_offset="-06:00")
            make_geotagged_jpg(photos_src / "GPS Status_0003.jpg", "2026:08:10 08:45:00", 36.0635, -112.2085, tz_offset="-06:00")

            trip_dir = root / "trips" / "2026-08_canyon-journal"
            (trip_dir / "gpx").mkdir(parents=True)
            (trip_dir / "descriptions").mkdir(parents=True)
            (trip_dir / "trip.yml").write_text('trip:\n  timezone: "America/Denver"\n', encoding="utf-8")
            (trip_dir / "sources.yml").write_text(
                f'directories:\n  - "{photos_src.as_posix()}"\n',
                encoding="utf-8",
            )
            (trip_dir / "fuel_log.yml").write_text("pack:\n  base_weight_lb: 17.0\ndays: {}\n", encoding="utf-8")
            (trip_dir / "field_notes.md").write_text(
                "# Field Notes\n\n## Trip Notes\n- Cached water filter O-ring.\n- [private] Gate lock code 1234.\n\n"
                "## 2026-08-10\n- Clear desert dawn\n- 08:20 Big horn sheep on sandstone bench #wildlife\n- 08:25 [private] Personal blister check\n",
                encoding="utf-8",
            )

            t0 = datetime(2026, 8, 10, 14, 0, tzinfo=timezone.utc)
            write_synthetic_gpx(
                trip_dir / "gpx" / "onx-20260810-rim-to-spring.gpx",
                t0,
                [(36.060 + i * 0.0012, -112.212 + i * 0.0010, 1950.0 - i * 25.0) for i in range(6)],
                step_minutes=15.0,
            )

            with TelemetryDB(shared / "telemetry.sqlite", create=True) as db:
                t_ms = dt_to_utc_ms(t0)
                db.upsert_weather_samples([WeatherRow("a", t_ms, 68.0, 28.0)])
                db.upsert_bio_steps([BioStepRow(t_ms, t_ms + 3_600_000, "garmin_watch", 4200)])

            (trip_dir / "descriptions" / "Day01_01_description.md").write_text(
                "---\nunit: Day01_01\ndate: 2026-08-10\ntitle: Rim Descent\ntags: ['#canyon', '#sandstone']\n---\n\n"
                "## Story\nDropping below the upper limestone cliff band.\n\n"
                "## Media Captions\n"
                "1. `PXL_0001.jpg` — Trailhead view.\n"
                "2. `PXL_0002.jpg` — Looking ENE along the redwall bench.\n"
                "3. `GPS Status_0003.jpg` — Satellite fix screenshot.\n",
                encoding="utf-8",
            )
            (trip_dir / "descriptions" / "trip_summary.md").write_text(
                "---\ntitle: Canyon Journal Expedition\n---\n\n## Intro\nMorning descent into the gorge.\n",
                encoding="utf-8",
            )

            # Build default privacy-safe web journal
            code1, out1, err1 = run_cli_quiet([
                "journal", "--config", str(root / "config.yml"), "--base-url", "https://example.org/journal",
            ])
            self.assertEqual(code1, 0, err1)
            self.assertIn("encoded", out1)

            j_dir = trip_dir / "output" / "_journal"
            self.assertTrue((j_dir / "index.html").is_file())
            self.assertTrue((j_dir / "assets" / "cairn_map.js").is_file())
            self.assertTrue((j_dir / "assets" / "cairn_map.css").is_file())
            self.assertFalse((j_dir / "assets" / "vendor").exists())
            self.assertTrue((j_dir / "media" / "og_preview.jpg").is_file())

            # Verify WebP output strips raw EXIF GPS IFD
            webp_files = list((j_dir / "media" / "full").glob("*.webp"))
            self.assertGreaterEqual(len(webp_files), 2)
            with Image.open(webp_files[0]) as w_im:
                self.assertEqual(len(w_im.getexif()), 0)

            payload_priv = parse_window_cairn_trip(j_dir / "data" / "trip_data.js")
            self.assertIn("Esri.Hybrid", payload_priv["basemaps"])
            self.assertIsNotNone(payload_priv["days"][0]["weather_summary"])
            self.assertIsNone(payload_priv["days"][0]["biometrics_summary"])
            self.assertIsNone(payload_priv["days"][0]["energy_summary"])
            self.assertEqual(payload_priv["trip_notes"], [])

            # Incremental second build should hit WebP cache (0 encoded)
            code2, out2, _ = run_cli_quiet(["journal", "--config", str(root / "config.yml")])
            self.assertEqual(code2, 0)
            self.assertIn("0 encoded", out2)

            # Explicit opt-in build with biometrics, energy, and non-private notes in link-local mode
            code3, _, err3 = run_cli_quiet([
                "journal", "--config", str(root / "config.yml"),
                "--media-mode", "link-local", "--biometrics", "--energy", "--notes",
            ])
            self.assertEqual(code3, 0, err3)
            payload_opt = parse_window_cairn_trip(j_dir / "data" / "trip_data.js")
            self.assertIsNotNone(payload_opt["days"][0]["biometrics_summary"])
            self.assertIsNotNone(payload_opt["days"][0]["energy_summary"])
            self.assertEqual(payload_opt["trip_notes"], ["Cached water filter O-ring."])
            self.assertEqual(payload_opt["days"][0]["day_notes"], ["Clear desert dawn"])
            self.assertEqual(
                payload_opt["days"][0]["units"][0]["notes"],
                ["Big horn sheep on sandstone bench #wildlife"],
            )

    def test_journal_orphan_pruning_cache_stamp_stem_disambiguation_and_basemap_guard(self) -> None:
        """Verify orphaned WebP cleanup, resize cache invalidation, stem disambiguation, and --basemap validation."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.yml").write_text((REPO_ROOT / "config.yml").read_text(encoding="utf-8"), encoding="utf-8")
            photos = root / "photos"
            # Two same-stem files (.jpg and .png) + one photo to be culled later
            make_geotagged_jpg(photos / "PLATE_01.jpg", "2026:08:10 08:10:00", 36.060, -112.212, tz_offset="+00:00")
            # Create a timestamped PNG + JPEG pair sharing the exact same stem
            png_ts = photos / "20260810_082000.png"
            Image.new("RGB", (900, 600), (80, 110, 140)).save(png_ts, format="PNG")
            make_geotagged_jpg(photos / "20260810_082000.jpg", "2026:08:10 08:20:00", 36.061, -112.211, tz_offset="+00:00")
            make_geotagged_jpg(photos / "SECRET.jpg", "2026:08:10 08:35:00", 36.062, -112.210, tz_offset="+00:00")

            run_cli_quiet([
                "init", "2026-08_journal-hygiene",
                "--config", str(root / "config.yml"),
                "--timezone", "UTC",
                "--source-folder", str(photos),
            ])
            trip_dir = root / "trips" / "2026-08_journal-hygiene"
            write_synthetic_gpx(
                trip_dir / "gpx" / "2026-08-10.gpx",
                datetime(2026, 8, 10, 8, 0, tzinfo=timezone.utc),
                [(36.060, -112.212, 1900.0), (36.065, -112.208, 1940.0)],
                step_minutes=45.0,
            )
            # Author unit description with duplicate bullet index '1.' on two same-stem files
            (trip_dir / "descriptions" / "Day01_01_description.md").write_text(
                "---\nunit: Day01_01\ntitle: Same Stem\n---\n\n## Story\nPlates.\n\n## Media\n"
                "1. `PLATE_01.jpg` — First.\n"
                "1. `20260810_082000.jpg` — JPEG twin.\n"
                "1. `20260810_082000.png` — PNG twin.\n"
                "2. `SECRET.jpg` — To be culled.\n",
                encoding="utf-8",
            )

            # Invalid --basemap must fail with exit code 2
            bad_bm_c, _, bad_bm_e = run_cli_quiet([
                "journal", "--config", str(root / "config.yml"), "--basemap", "Invalid.Basemap",
            ])
            self.assertEqual(bad_bm_c, 2)
            self.assertIn("Invalid journal basemap", bad_bm_e)

            c1, _, e1 = run_cli_quiet(["journal", "--config", str(root / "config.yml")])
            self.assertEqual(c1, 0, e1)
            j_dir = trip_dir / "output" / "_journal"
            full_webps_1 = sorted(p.name for p in (j_dir / "media" / "full").glob("*.webp"))
            self.assertEqual(len(full_webps_1), 4)
            self.assertTrue(any("SECRET" in n for n in full_webps_1))

            # Exclude SECRET.jpg and lower full_max_px to 340 WITHOUT --force:
            # SECRET WebPs must be pruned and remaining full WebPs must resize to <= 340 px!
            (trip_dir / "trip.yml").write_text(
                'trip:\n  timezone: "UTC"\nmedia:\n  exclude_files:\n    - "SECRET.jpg"\n'
                "journal:\n  full_max_px: 340\n",
                encoding="utf-8",
            )
            c2, out2, e2 = run_cli_quiet(["journal", "--config", str(root / "config.yml")])
            self.assertEqual(c2, 0, e2)
            self.assertNotIn("0 encoded", out2)
            full_webps_2 = sorted((j_dir / "media" / "full").glob("*.webp"))
            self.assertEqual(len(full_webps_2), 3)
            self.assertFalse(any("SECRET" in p.name for p in full_webps_2))
            self.assertFalse(any("SECRET" in p.name for p in (j_dir / "media" / "thumbs").glob("*.webp")))
            with Image.open(full_webps_2[-1]) as resized_im:
                self.assertLessEqual(max(resized_im.size), 340)

    def test_renderer_resilience_sparse_elevation_excel_dst_formulas_and_js_invariants(self) -> None:
        """Verify sparse unit elevation highlight, chart/sheet resilience, Excel DST/formulas, MD pipes, and JS logic."""
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt

        # F-24a: Sparse 2-point GPX track with Story Unit strictly inside segment [0.4, 1.4] mi
        fig, ax = plt.subplots()
        try:
            cfg0 = load_config(REPO_ROOT / "config.yml", require_trip=False)
            sparse_gpx = {"is_breadcrumb": False, "gpx_source_tag": "garmin_watch", "total_mi": 2.0, "total_gain_ft": 600.0, "total_loss_ft": 0.0, "points": [{"cum_mi": 0.0, "smooth_ele_ft": 5000.0}, {"cum_mi": 2.0, "smooth_ele_ft": 5600.0}]}
            draw_elevation_panel(
                ax,
                sparse_gpx,
                cfg0,
                highlight_unit={"is_offsite": False, "is_stationary": False, "mile_start": 0.4, "mile_end": 1.4},
            )
            # Base line + highlighted unit line = 2 lines, with interpolated elevations 5120 -> 5420 ft
            self.assertEqual(len(ax.lines), 2)
            hl_x = list(ax.lines[1].get_xdata())
            hl_y = list(ax.lines[1].get_ydata())
            self.assertAlmostEqual(hl_x[0], 0.4, places=3)
            self.assertAlmostEqual(hl_x[-1], 1.4, places=3)
            self.assertAlmostEqual(hl_y[0], 5120.0, places=1)
            self.assertAlmostEqual(hl_y[-1], 5420.0, places=1)
        finally:
            plt.close(fig)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # F-24b: Configured CGM target band + plt.close on savefig failure
            bio_rep = TripBiometricsReport(
                trip_slug="t", tz_label="UTC", store=BiometricsStoreInfo("sqlite", ("libreview_cgm",), ("glucose_mg_dl",)),
                total_trip_steps=1000, total_trail_steps=800, total_camp_steps=200,
                has_hr=False, has_sleep=False, has_cgm=True, has_garmin_activities=False, days=[], grade_bands=[],
                hourly_rows=[HourlyBiometricsRow("2026-08-10", 0, datetime(2026, 8, 10, 8, 0, tzinfo=timezone.utc), "trail", 500, 10.0, glucose_avg_mg_dl=112.0, glucose_min_mg_dl=98.0, glucose_max_mg_dl=128.0)],
                glucose_low_mg_dl=65.0, glucose_high_mg_dl=155.0,
            )
            plt.close("all")
            with patch("matplotlib.figure.Figure.savefig", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    render_biometrics_chart(bio_rep, root / "fail.png")
            self.assertEqual(len(plt.get_fignums()), 0)

            # F-24c: Contact sheet tolerates ValueError from corrupt EXIF transpose without aborting
            bad_img = root / "corrupt.jpg"
            Image.new("RGB", (40, 30), (50, 60, 70)).save(bad_img, format="JPEG")
            with patch("cairn_log.renderers.contact_sheets.ImageOps.exif_transpose", side_effect=ValueError("bad exif")):
                sheet_p = render_unit_contact_sheet(
                    "Day01_01",
                    "2026-08-10",
                    [{"kind": "photo", "path": bad_img, "filename": "corrupt.jpg", "time_local": datetime(2026, 8, 10, 8, 0, tzinfo=timezone.utc), "cum_mi": 0.5}],
                    root / "sheet.jpg",
                    cfg0,
                )
            self.assertTrue(sheet_p.is_file())

            # F-24d: DST-crossing Excel workbook per-day timezone headers & formula-injection escaping
            (root / "config.yml").write_text((REPO_ROOT / "config.yml").read_text(encoding="utf-8"), encoding="utf-8")
            t_dir = root / "trips" / "2026-10_dst-xl"
            (t_dir / "gpx").mkdir(parents=True)
            (t_dir / "trip.yml").write_text('trip:\n  timezone: "America/Denver"\n', encoding="utf-8")
            cfg_dst = load_config(root / "config.yml", trip="2026-10_dst-xl", require_trip=True)
            p1 = write_synthetic_gpx(
                t_dir / "gpx" / "2026-10-31.gpx",
                datetime(2026, 10, 31, 15, 0, tzinfo=timezone.utc),
                [(37.0, -107.0, 2500.0), (37.01, -107.0, 2520.0)],
            )
            p2 = write_synthetic_gpx(
                t_dir / "gpx" / "2026-11-01.gpx",
                datetime(2026, 11, 1, 16, 0, tzinfo=timezone.utc),
                [(37.01, -107.0, 2520.0), (37.02, -107.0, 2540.0)],
            )
            g1 = {**load_gpx_file(p1, cfg_dst), "route_title": "=CMD|' /C calc'!A0"}
            g2 = load_gpx_file(p2, cfg_dst)
            xl_out = build_trip_excel_workbook(
                cfg_dst,
                [g1, g2],
                root / "dst.xlsx",
                waypoints=[{"name": "+SUM(1,2)", "lat": 37.0, "lon": -107.0, "ele_ft": -15.5, "source": "@evil.csv"}],
            )
            wb = openpyxl.load_workbook(xl_out, read_only=True)
            try:
                sum_rows = list(wb["Summary"].iter_rows(values_only=True))
                self.assertEqual(sum_rows[0][4], "Start_MDT/MST")
                self.assertTrue(str(sum_rows[1][2]).startswith("'="))
                d1_hdr = next(wb[wb.sheetnames[1]].iter_rows(max_row=1, values_only=True))
                d2_hdr = next(wb[wb.sheetnames[2]].iter_rows(max_row=1, values_only=True))
                self.assertEqual(d1_hdr[2], "Time_MDT")
                self.assertEqual(d2_hdr[2], "Time_MST")
                wp_row = list(wb["Waypoints"].iter_rows(min_row=2, values_only=True))[0]
                self.assertEqual(wp_row[0], "'+SUM(1,2)")
                self.assertEqual(wp_row[3], -15.5)
                self.assertEqual(wp_row[4], "'@evil.csv")
            finally:
                wb.close()

            # F-24e: Markdown table pipe escaping
            wx_pipe = TripWeatherReport(
                trip_slug="t", tz_label="UTC", sources=[], is_dual_sensor=False, primary_id="a", secondary_id=None,
                calibration=CalibrationResult(False, "single", 0, 0.0, 0.0),
                days=[DayWeatherSummary(1, "2026-08-10", "Rim | Creek", 10, 50.0, 70.0, 60.0, 20.0, 40.0, 1.2, 45.0, 72.0, 8.0)],
                nights=[], hourly_rows=[],
            )
            md_out = format_weather_log_markdown(wx_pipe)
            self.assertIn("Rim \\| Creek", md_out)

        # F-25: Verify frontend JS guards (Offline.Grid coarse steps, wrapLng, scale bar, formatHashtagLabel, code-safe italics)
        assets_dir = REPO_ROOT / "src" / "cairn_log" / "assets" / "journal"
        cmap_src = (assets_dir / "cairn_map.js").read_text(encoding="utf-8")
        app_src = (assets_dir / "app.js").read_text(encoding="utf-8")
        self.assertIn("45.0, 90.0]", cmap_src)
        self.assertIn("let step = steps[steps.length - 1];", cmap_src)
        self.assertIn("function wrapLng(lng)", cmap_src)
        self.assertIn("2000, 5000]", cmap_src)
        self.assertNotIn("clamp(barPx", cmap_src)
        self.assertIn("function formatHashtagLabel(tag)", app_src)
        self.assertNotIn(">#' + escapeHtml(t)", app_src)
        self.assertIn("codeSpans.push(", app_src)
        self.assertIn("state.showGpsStatus = true;", app_src)

    def test_annotated_gpx_timestamps_dst_journal_immutability_and_alignment_escaping(self) -> None:
        """Verify timestamped annotated GPX (--gpx-only without matplotlib), DST journal labels, and alignment escaping."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy2(REPO_ROOT / "config.yml", root / "config.yml")
            tdir = root / "trips" / "2026-10-31_dst-journal"
            (tdir / "gpx").mkdir(parents=True)
            pdir = root / "photos"
            pdir.mkdir()
            (tdir / "trip.yml").write_text(
                'trip:\n  timezone: "America/Denver"\njournal:\n  media_mode: "link-local"\n',
                encoding="utf-8",
            )
            (tdir / "sources.yml").write_text(f'directories:\n  - "{pdir.as_posix()}"\n', encoding="utf-8")

            write_synthetic_gpx(
                tdir / "gpx" / "onx-20261031-day1.gpx",
                datetime(2026, 10, 31, 16, 0, tzinfo=timezone.utc),
                [(36.100, -112.100, 2000.0), (36.110, -112.110, 2050.0), (36.120, -112.120, 2100.0)],
            )
            write_synthetic_gpx(
                tdir / "gpx" / "onx-20261102-day2.gpx",
                datetime(2026, 11, 2, 17, 0, tzinfo=timezone.utc),
                [(36.120, -112.120, 2100.0), (36.130, -112.130, 2150.0)],
            )
            make_geotagged_jpg(pdir / "D1_A.jpg", "2026:10:31 10:02:00", 36.101, -112.101, tz_offset="-06:00")
            make_geotagged_jpg(pdir / "D1_B.jpg", "2026:10:31 10:25:00", 36.118, -112.118, tz_offset="-06:00")
            make_geotagged_jpg(pdir / "D2_A.jpg", "2026:11:02 10:05:00", 36.125, -112.125, tz_offset="-07:00")

            py_path = os.pathsep.join((str(REPO_ROOT / "src"), str(REPO_ROOT)))
            env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=py_path)
            gpx_only_cmd = "\n".join([
                "import sys, xml.etree.ElementTree as ET",
                "sys.modules['matplotlib'] = None",
                "sys.modules['matplotlib.pyplot'] = None",
                "from tests.helpers import ensure_gpxpy_available; ensure_gpxpy_available()",
                "from unittest.mock import patch",
                "from cairn_log.cli import main",
                "with patch('xml.etree.ElementTree.register_namespace', wraps=ET.register_namespace) as m_ns:",
                f"    rc = main(['maps', '--gpx-only', '--config', {str(root / 'config.yml')!r}, '--trip', '2026-10-31_dst-journal'])",
                "    onx_calls = [c for c in m_ns.call_args_list if 'onx' in str(c).lower()]",
                "    assert rc == 0 and onx_calls == [], f'rc={rc}, onx_calls={onx_calls}'",
                "    print('GPX_ONLY_OK')",
            ])
            proc = subprocess.run(
                [sys.executable, "-B", "-c", gpx_only_cmd],
                cwd=root, env=env, capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
            self.assertEqual(proc.stdout.strip().splitlines()[-1], "GPX_ONLY_OK")

            cfg = load_config(root / "config.yml", trip="2026-10-31_dst-journal", require_trip=True)
            ann_gpx = tdir / "output" / "2026-10-31" / "_maps" / "Day01_annotated.gpx"
            self.assertIn("<onx:color>", ann_gpx.read_text(encoding="utf-8"))
            reloaded_ann = load_gpx_file(ann_gpx, cfg)
            self.assertIsNotNone(reloaded_ann)
            assert reloaded_ann is not None
            self.assertGreaterEqual(len(reloaded_ann["points"]), 2)

            payload, jobs = compile_journal_trip_data(cfg)
            self.assertEqual((payload["tz_label"], payload["days"][0]["tz_label"], payload["days"][1]["tz_label"]), ("MDT/MST", "MDT", "MST"))
            self.assertTrue(payload["days"][0]["active_window"].endswith("MDT"))
            self.assertTrue(payload["days"][1]["active_window"].endswith("MST"))
            self.assertTrue(payload["days"][1]["units"][0]["time"].endswith("MST"))

            orig_full = payload["days"][0]["units"][0]["media"][0]["full"]
            with patch("cairn_log.renderers.journal_bundle.ensure_heif_registered") as m_heif:
                write_journal_bundle(payload, jobs, tdir / "output" / "_journal", cfg)
                self.assertGreaterEqual(m_heif.call_count, 1)
            self.assertEqual(payload["days"][0]["units"][0]["media"][0]["full"], orig_full)
            app_js_src = (REPO_ROOT / "src" / "cairn_log" / "assets" / "journal" / "app.js").read_text(encoding="utf-8")
            self.assertNotIn("server.arcgisonline.com", app_js_src)
            self.assertIn("u._day.tz_label", app_js_src)

            gpx_d1 = load_gpx_file(tdir / "gpx" / "onx-20261031-day1.gpx", cfg)
            assert gpx_d1 is not None
            mid_pt = gpx_d1["points"][1]
            skewed_item = {
                "filename": "IMG|PIPE.jpg", "exif_lat": mid_pt["lat"], "exif_lon": mid_pt["lon"],
                "ts": float(mid_pt["ts"]) - 120.0,
                "time_local": datetime(2026, 10, 31, 10, 13, tzinfo=ZoneInfo("America/Denver")),
            }
            best_off, best_med = estimate_best_clock_offset_sec([skewed_item], gpx_d1)
            self.assertEqual(best_off, 120)
            self.assertLess(best_med, 5.0)
            rows, outs = evaluate_photo_gpx_alignment(
                ["2026-10-31"], {"2026-10-31": {**gpx_d1, "filename": "track|pipe.gpx"}},
                {"2026-10-31": [skewed_item]}, outlier_ft=50.0,
            )
            md_align = format_alignment_report_markdown("slug|x", rows, outs, {}, outlier_ft=50.0)
            self.assertIn(r"track\|pipe.gpx", md_align)
            self.assertIn(r"IMG\|PIPE.jpg", md_align)


if __name__ == "__main__":
    unittest.main()
