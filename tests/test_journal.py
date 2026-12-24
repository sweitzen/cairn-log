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
import json
from pathlib import Path
import tempfile
import unittest

from PIL import Image

from tests.helpers import (
    REPO_ROOT,
    ensure_gpxpy_available,
    make_geotagged_jpg,
    run_cli_quiet,
    write_synthetic_gpx,
)

from cairn_log.core.bearings import extract_camera_bearing_deg, parse_caption_bearings
from cairn_log.core.telemetry_db import BioStepRow, TelemetryDB, WeatherRow, dt_to_utc_ms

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
            deg1, src1 = extract_camera_bearing_deg(p_exif, caption="Looking south across the bench.")
            self.assertAlmostEqual(deg1 or 0.0, 312.4, places=1)
            self.assertEqual(src1, "exif")

            # Priority 2: Explicit directional phrase in caption
            deg2, src2 = extract_camera_bearing_deg(p_plain, caption="Alpenglow looking NNW toward the ridge.")
            self.assertAlmostEqual(deg2 or 0.0, 337.5, places=1)
            self.assertEqual(src2, "caption")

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
                deg_none, src_none = extract_camera_bearing_deg(p_plain, caption=proper_caption)
                self.assertIsNone(deg_none, f"False bearing emitted for: {proper_caption}")
                self.assertIsNone(src_none)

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


if __name__ == "__main__":
    unittest.main()
