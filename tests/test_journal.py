"""
cairn-log :: Interactive Static HTML Trip Journal Tests (`cairn journal`)
=========================================================================

Verifies end-to-end compilation of ``trips/<slug>/output/_journal/``, WebP
thumbnail/lightbox transcoding, raw EXIF GPS stripping, ``--media-mode
link-local`` relative path linking, 3-tier camera viewing bearings, ``GPS
Status`` screenshot flagging, privacy-by-default telemetry exclusions vs.
explicit opt-in flags, incremental caching vs. ``--force``, and ``cairn status``
reporting.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

from cairn_log.cli import main as cli_main
from cairn_log.core.journal import extract_camera_bearing_deg
from tests._helpers import _make_geotagged_jpg


def _write_two_day_gpx(gpx_dir: Path) -> None:
    """Create two synthetic daily GPX 1.1 tracks for 2026-11-22 and 2026-11-23."""
    import gpxpy.gpx

    gpx_dir.mkdir(parents=True, exist_ok=True)
    specs = [
        ("onx-20261122-hermit-th-to-santa-maria.gpx", datetime(2026, 11, 22, 20, 0, tzinfo=timezone.utc), 36.0600, -112.2120, 1980.0),
        ("onx-20261123-santa-maria-to-hermit-creek.gpx", datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc), 36.0710, -112.2050, 1480.0),
    ]
    for fn, t0, lat0, lon0, ele0 in specs:
        g = gpxpy.gpx.GPX()
        g.creator = "onX Backcountry"
        trk = gpxpy.gpx.GPXTrack(name=fn)
        seg = gpxpy.gpx.GPXTrackSegment()
        for idx in range(8):
            seg.points.append(
                gpxpy.gpx.GPXTrackPoint(
                    lat0 + idx * 0.0012,
                    lon0 + idx * 0.0010,
                    elevation=ele0 - idx * 24.0,
                    time=t0 + timedelta(minutes=15 * idx),
                )
            )
        trk.segments.append(seg)
        g.tracks.append(trk)
        (gpx_dir / fn).write_text(g.to_xml(), encoding="utf-8")


def _make_jpg_with_bearing(path: Path, dt_str: str, lat: float, lon: float, bearing_deg: float) -> None:
    """Write a synthetic geotagged JPEG containing EXIF GPSImgDirection (tag 17)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (96, 72), (110, 130, 145))
    exif = Image.Exif()
    exif[271] = "samsung"
    exif[272] = "Galaxy S25 Ultra"
    exif[306] = dt_str
    exif[0x8769] = {36867: dt_str, 36881: "-07:00"}

    def _dms(v: float) -> tuple[float, float, float]:
        """Convert decimal degrees into ``(deg, min, sec)`` EXIF components."""
        av = abs(v)
        d = int(av)
        mf = (av - d) * 60.0
        m = int(mf)
        s = (mf - m) * 60.0
        return (float(d), float(m), float(s))

    exif[0x8825] = {
        1: "N" if lat >= 0 else "S",
        2: _dms(lat),
        3: "E" if lon >= 0 else "W",
        4: _dms(lon),
        5: 0,
        6: 1850.0,
        16: "T",
        17: float(bearing_deg),
    }
    img.save(path, format="JPEG", exif=exif)


def _parse_window_cairn_trip(js_path: Path) -> dict:
    """Parse ``window.CAIRN_TRIP = {...};`` back into a Python dictionary."""
    raw = js_path.read_text(encoding="utf-8").strip()
    prefix = "window.CAIRN_TRIP = "
    if not raw.startswith(prefix) or not raw.endswith(";"):
        raise AssertionError(f"Unexpected trip_data.js wrapper: {raw[:60]!r}")
    return json.loads(raw[len(prefix) : -1])



JS_KEYWORDS: frozenset[str] = frozenset({
    "var", "let", "const", "function", "return", "if", "else", "for", "while", "do",
    "switch", "case", "default", "break", "continue", "try", "catch", "finally", "throw",
    "new", "typeof", "instanceof", "in", "of", "void", "delete", "this", "true", "false", "null",
})


def _tokenize_js(src: str) -> list[tuple[str, str, int]]:
    """Tokenize JavaScript source into ``(kind, value, line_no)`` tuples, rejecting unescaped newlines."""
    tokens: list[tuple[str, str, int]] = []
    i = 0
    n = len(src)
    line = 1
    prev_kind = "START"
    prev_val = ""
    multi_ops = (
        "===", "!==", ">>>", "<<=", ">>=", "&&", "||", "==", "!=", "<=", ">=",
        "+=", "-=", "*=", "/=", "%=", "++", "--", "<<", ">>", "=>",
    )

    while i < n:
        ch = src[i]
        if ch == "\n":
            line += 1
            i += 1
            continue
        if ch in " \t\r":
            i += 1
            continue
        if ch == "/" and i + 1 < n and src[i + 1] == "/":
            while i < n and src[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and src[i + 1] == "*":
            i += 2
            while i + 1 < n and not (src[i] == "*" and src[i + 1] == "/"):
                if src[i] == "\n":
                    line += 1
                i += 1
            if i + 1 >= n:
                raise SyntaxError(f"Unclosed block comment at L{line}")
            i += 2
            continue
        if ch in ("'", '"'):
            q = ch
            st_line = line
            i += 1
            buf = [q]
            closed = False
            while i < n:
                c = src[i]
                if c == "\\":
                    if i + 1 >= n or src[i + 1] in ("\n", "\r"):
                        raise SyntaxError(f"Invalid string escape at L{line}")
                    buf.append(src[i : i + 2])
                    i += 2
                    continue
                if c in ("\n", "\r"):
                    raise SyntaxError(f"Unescaped newline in string at L{st_line}")
                buf.append(c)
                i += 1
                if c == q:
                    closed = True
                    break
            if not closed:
                raise SyntaxError(f"Unclosed string at L{st_line}")
            tok = ("STRING", "".join(buf), st_line)
            tokens.append(tok)
            prev_kind, prev_val = tok[0], tok[1]
            continue
        if ch == "/":
            can_regex = (
                prev_kind in ("START", "OP", "PUNCT") and prev_val not in (")", "]", "++", "--")
            ) or (
                prev_kind == "KW" and prev_val in ("return", "throw", "case", "typeof", "void", "delete", "in", "of", "new", "else", "do")
            )
            if can_regex:
                st_line = line
                i += 1
                in_cls = False
                buf = ["/"]
                closed = False
                while i < n:
                    c = src[i]
                    if c == "\\":
                        if i + 1 >= n or src[i + 1] in ("\n", "\r"):
                            raise SyntaxError(f"Invalid regex escape at L{st_line}")
                        buf.append(src[i : i + 2])
                        i += 2
                        continue
                    if c in ("\n", "\r"):
                        raise SyntaxError(f"Unescaped newline in regex at L{st_line}")
                    if c == "[":
                        in_cls = True
                    elif c == "]":
                        in_cls = False
                    elif c == "/" and not in_cls:
                        buf.append("/")
                        i += 1
                        while i < n and src[i].isalpha():
                            if src[i] not in "gimsuyd":
                                raise SyntaxError(f"Invalid regex flag '{src[i]}' at L{st_line}")
                            buf.append(src[i])
                            i += 1
                        closed = True
                        break
                    buf.append(c)
                    i += 1
                if not closed:
                    raise SyntaxError(f"Unclosed regex at L{st_line}")
                tok = ("REGEX", "".join(buf), st_line)
                tokens.append(tok)
                prev_kind, prev_val = tok[0], tok[1]
                continue
        if ch.isdigit() or (ch == "." and i + 1 < n and src[i + 1].isdigit()):
            st = i
            while i < n and (src[i].isdigit() or src[i] in ".eExXabcdefABCDEF+-"):
                if src[i] in "+-" and src[i - 1] not in "eE":
                    break
                i += 1
            tok = ("NUMBER", src[st:i], line)
            tokens.append(tok)
            prev_kind, prev_val = tok[0], tok[1]
            continue
        if ch.isalpha() or ch in ("_", "$"):
            st = i
            while i < n and (src[i].isalnum() or src[i] in ("_", "$")):
                i += 1
            word = src[st:i]
            tok = ("KW" if word in JS_KEYWORDS else "IDENT", word, line)
            tokens.append(tok)
            prev_kind, prev_val = tok[0], tok[1]
            continue
        matched_op = next((op for op in multi_ops if src.startswith(op, i)), None)
        if matched_op:
            tok = ("OP", matched_op, line)
            tokens.append(tok)
            prev_kind, prev_val = tok[0], tok[1]
            i += len(matched_op)
            continue
        if ch in "()[]{};,.:?":
            tok = ("PUNCT", ch, line)
            tokens.append(tok)
            prev_kind, prev_val = tok[0], tok[1]
            i += 1
            continue
        if ch in "+-*/%<>=!&|^~":
            tok = ("OP", ch, line)
            tokens.append(tok)
            prev_kind, prev_val = tok[0], tok[1]
            i += 1
            continue
        raise SyntaxError(f"Unexpected character {ch!r} at L{line}")

    tokens.append(("EOF", "", line))
    return tokens


class _JSGrammarValidator:
    """Recursive-descent ES5/ES6 parser verifying full statement and expression syntax."""

    BIN_OPS: frozenset[str] = frozenset({
        "||", "&&", "|", "^", "&", "===", "!==", "==", "!=",
        "<", ">", "<=", ">=", "instanceof", "in", "<<", ">>", ">>>",
        "+", "-", "*", "/", "%",
    })

    def __init__(self, tokens: list[tuple[str, str, int]]) -> None:
        self.tokens = tokens
        self.pos = 0

    def peek(self) -> tuple[str, str, int]:
        """Return the current lookahead token."""
        return self.tokens[min(len(self.tokens) - 1, self.pos)]

    def consume(self, expected_val: str | None = None, expected_kind: str | None = None) -> tuple[str, str, int]:
        """Advance past the current token, raising ``SyntaxError`` on mismatch."""
        tok = self.peek()
        if expected_val is not None and tok[1] != expected_val:
            raise SyntaxError(f"Expected {expected_val!r} at L{tok[2]}, got {tok[0]} {tok[1]!r}")
        if expected_kind is not None and tok[0] != expected_kind:
            raise SyntaxError(f"Expected {expected_kind} at L{tok[2]}, got {tok[0]} {tok[1]!r}")
        self.pos += 1
        return tok

    def match_val(self, *vals: str) -> bool:
        """Consume and return ``True`` if the lookahead value is in ``vals``."""
        if self.peek()[1] in vals:
            self.pos += 1
            return True
        return False

    def parse_program(self) -> None:
        """Parse an entire JS script until ``EOF``."""
        while self.peek()[0] != "EOF":
            self.parse_statement()

    def parse_block(self) -> None:
        """Parse a brace-delimited statement block."""
        self.consume("{")
        while self.peek()[1] != "}":
            if self.peek()[0] == "EOF":
                raise SyntaxError("Unclosed '{' before EOF")
            self.parse_statement()
        self.consume("}")

    def parse_statement(self) -> None:
        """Parse a single JS declaration, control-flow block, or expression statement."""
        kind, val, ln = self.peek()
        if val == "{":
            self.parse_block()
            return
        if val == ";":
            self.consume(";")
            return
        if kind == "KW":
            if val in ("var", "let", "const"):
                self.parse_var_stmt()
                self.match_val(";")
                return
            if val == "function":
                self.parse_function(require_name=True)
                return
            if val == "return":
                self.consume("return")
                nxt = self.peek()
                if nxt[1] not in (";", "}") and nxt[2] == ln:
                    self.parse_expression()
                elif nxt[1] not in (";", "}") and nxt[2] > ln:
                    raise SyntaxError(f"Suspicious newline after 'return' at L{ln}")
                self.match_val(";")
                return
            if val == "if":
                self.consume("if")
                self.consume("(")
                self.parse_expression()
                self.consume(")")
                self.parse_statement()
                if self.match_val("else"):
                    self.parse_statement()
                return
            if val == "for":
                self.consume("for")
                self.consume("(")
                if self.peek()[1] in ("var", "let", "const"):
                    self.parse_var_stmt()
                    if self.peek()[1] in ("in", "of"):
                        self.consume()
                        self.parse_expression()
                        self.consume(")")
                        self.parse_statement()
                        return
                elif self.peek()[1] != ";":
                    self.parse_expression()
                    if self.peek()[1] in ("in", "of"):
                        self.consume()
                        self.parse_expression()
                        self.consume(")")
                        self.parse_statement()
                        return
                self.consume(";")
                if self.peek()[1] != ";":
                    self.parse_expression()
                self.consume(";")
                if self.peek()[1] != ")":
                    self.parse_expression()
                self.consume(")")
                self.parse_statement()
                return
            if val == "while":
                self.consume("while")
                self.consume("(")
                self.parse_expression()
                self.consume(")")
                self.parse_statement()
                return
            if val == "do":
                self.consume("do")
                self.parse_statement()
                self.consume("while")
                self.consume("(")
                self.parse_expression()
                self.consume(")")
                self.match_val(";")
                return
            if val in ("break", "continue"):
                self.consume()
                self.match_val(";")
                return
            if val == "throw":
                self.consume("throw")
                self.parse_expression()
                self.match_val(";")
                return
            if val == "try":
                self.consume("try")
                self.parse_block()
                if self.match_val("catch"):
                    if self.match_val("("):
                        self.consume(expected_kind="IDENT")
                        self.consume(")")
                    self.parse_block()
                if self.match_val("finally"):
                    self.parse_block()
                return
        self.parse_expression()
        nxt = self.peek()
        if nxt[1] == ";":
            self.consume(";")
        elif nxt[1] != "}" and nxt[0] != "EOF":
            prev_ln = self.tokens[self.pos - 1][2]
            if nxt[2] == prev_ln:
                raise SyntaxError(f"Unexpected token {nxt[0]} {nxt[1]!r} on L{nxt[2]} without operator")

    def parse_var_stmt(self) -> None:
        """Parse ``var`` / ``let`` / ``const`` variable declarators."""
        self.consume()
        while True:
            if self.peek()[0] not in ("IDENT", "KW"):
                raise SyntaxError(f"Expected identifier at L{self.peek()[2]}")
            self.consume()
            if self.match_val("="):
                self.parse_assignment_expr()
            if not self.match_val(","):
                break

    def parse_function(self, require_name: bool) -> None:
        """Parse a function declaration or anonymous function expression."""
        self.consume("function")
        if self.peek()[0] == "IDENT":
            self.consume()
        elif require_name:
            raise SyntaxError(f"Function missing name at L{self.peek()[2]}")
        self.consume("(")
        if self.peek()[1] != ")":
            while True:
                self.consume(expected_kind="IDENT")
                if not self.match_val(","):
                    break
        self.consume(")")
        self.parse_block()

    def parse_expression(self) -> None:
        """Parse comma-separated expressions."""
        self.parse_assignment_expr()
        while self.match_val(","):
            self.parse_assignment_expr()

    def parse_assignment_expr(self) -> None:
        """Parse assignment or conditional expressions."""
        self.parse_conditional_expr()
        if self.peek()[1] in ("=", "+=", "-=", "*=", "/=", "%=", "<<=", ">>="):
            self.consume()
            self.parse_assignment_expr()

    def parse_conditional_expr(self) -> None:
        """Parse ternary ``cond ? a : b`` expressions."""
        self.parse_binary_expr()
        if self.match_val("?"):
            self.parse_assignment_expr()
            self.consume(":")
            self.parse_assignment_expr()

    def parse_binary_expr(self) -> None:
        """Parse binary operator chains."""
        self.parse_unary_expr()
        while self.peek()[1] in self.BIN_OPS:
            self.consume()
            self.parse_unary_expr()

    def parse_unary_expr(self) -> None:
        """Parse unary prefix operators and ``new`` expressions."""
        if self.peek()[1] in ("!", "~", "+", "-", "++", "--", "typeof", "void", "delete"):
            self.consume()
            self.parse_unary_expr()
            return
        if self.peek()[1] == "new":
            self.consume("new")
            self.parse_lhs_expr()
            return
        self.parse_postfix_expr()

    def parse_postfix_expr(self) -> None:
        """Parse postfix ``++`` / ``--`` operators."""
        self.parse_lhs_expr()
        if self.peek()[1] in ("++", "--") and self.peek()[2] == self.tokens[self.pos - 1][2]:
            self.consume()

    def parse_lhs_expr(self) -> None:
        """Parse member accesses, computed indexing, and call argument lists."""
        self.parse_primary_expr()
        while True:
            nxt = self.peek()
            if nxt[1] == ".":
                self.consume(".")
                if self.peek()[0] not in ("IDENT", "KW"):
                    raise SyntaxError(f"Expected property after '.' at L{self.peek()[2]}")
                self.consume()
            elif nxt[1] == "[":
                self.consume("[")
                self.parse_expression()
                self.consume("]")
            elif nxt[1] == "(":
                self.consume("(")
                if self.peek()[1] != ")":
                    while True:
                        self.parse_assignment_expr()
                        if not self.match_val(","):
                            break
                self.consume(")")
            else:
                break

    def parse_primary_expr(self) -> None:
        """Parse literals, identifiers, parenthesized expressions, arrays, and objects."""
        kind, val, ln = self.peek()
        if kind in ("NUMBER", "STRING", "REGEX"):
            self.consume()
            return
        if kind == "IDENT" or (kind == "KW" and val in ("this", "true", "false", "null")):
            self.consume()
            return
        if val == "function":
            self.parse_function(require_name=False)
            return
        if val == "(":
            self.consume("(")
            self.parse_expression()
            self.consume(")")
            return
        if val == "[":
            self.consume("[")
            while self.peek()[1] != "]":
                if self.peek()[1] == ",":
                    self.consume(",")
                    continue
                self.parse_assignment_expr()
                if not self.match_val(","):
                    break
            self.consume("]")
            return
        if val == "{":
            self.consume("{")
            while self.peek()[1] != "}":
                if self.peek()[0] not in ("IDENT", "STRING", "NUMBER", "KW"):
                    raise SyntaxError(f"Invalid object key at L{self.peek()[2]}")
                self.consume()
                self.consume(":")
                self.parse_assignment_expr()
                if not self.match_val(","):
                    break
            self.consume("}")
            return
        raise SyntaxError(f"Unexpected token {kind} {val!r} at L{ln}")


class TestJournalPipeline(unittest.TestCase):
    """End-to-end tests for ``cairn journal`` static HTML/WebP compilation."""

    def test_bundled_javascript_assets_parse_full_es_grammar(self) -> None:
        """Verify vendor/leaflet.js and app.js pass full recursive-descent JS statement/expression parsing."""
        assets_root = Path(__file__).resolve().parents[1] / "src" / "cairn_log" / "assets" / "journal"
        for rel in ("vendor/leaflet.js", "app.js"):
            src = (assets_root / rel).read_text(encoding="utf-8")
            tokens = _tokenize_js(src)
            _JSGrammarValidator(tokens).parse_program()

    def test_camera_bearing_tier1_exif_and_tier2_caption(self) -> None:
        """Verify 3-tier camera bearing extraction prioritizes EXIF over caption prose."""
        with tempfile.TemporaryDirectory() as tmp:
            p_exif = Path(tmp) / "shot_exif.jpg"
            _make_jpg_with_bearing(p_exif, "2026:11:22 13:15:00", 36.061, -112.211, 315.0)
            deg, src = extract_camera_bearing_deg(p_exif, "Looking southeast across the gorge.", "photo")
            self.assertEqual((deg, src), (315.0, "exif"))

            p_plain = Path(tmp) / "shot_plain.jpg"
            _make_geotagged_jpg(p_plain, "2026:11:22 13:20:00", 36.062, -112.210)
            deg2, src2 = extract_camera_bearing_deg(p_plain, "Wide view looking north-northeast toward Isis Temple.", "photo")
            self.assertEqual((deg2, src2), (22.5, "caption"))

            deg3, src3 = extract_camera_bearing_deg(p_plain, "Close-up of a barrel cactus beside the trail.", "photo")
            self.assertEqual((deg3, src3), (None, None))

    def test_journal_web_and_link_local_privacy_webp_and_status(self) -> None:
        """Verify multi-day WebP journal build, EXIF stripping, GPS Status flag, privacy defaults & link-local mode."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            trip_dir = root / "trips" / "2026-11-22-grand-canyon"
            photos_src = root / "master_photos"
            photos_src.mkdir(parents=True)

            # Initialize workspace with field_notes.md
            rc = cli_main([
                "init",
                str(trip_dir),
                "--tz",
                "America/Phoenix",
                "--tz-label",
                "MST",
                "--photos",
                photos_src.as_posix(),
                "--with-notes",
            ])
            self.assertEqual(rc, 0)

            _write_two_day_gpx(trip_dir / "gpx")

            # Create Day 1 photos (including a GPS Status screenshot + EXIF bearing) and Day 2 photo + MP4 clip
            _make_jpg_with_bearing(photos_src / "20261122_131500.jpg", "2026:11:22 13:15:00", 36.0612, -112.2110, 45.0)
            _make_geotagged_jpg(photos_src / "20261122_133000_GPS Status.jpg", "2026:11:22 13:30:00", 36.0624, -112.2100)
            _make_geotagged_jpg(photos_src / "20261123_083000.jpg", "2026:11:23 08:30:00", 36.0734, -112.2030)
            (photos_src / "20261123_084500.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom")

            # Export story units
            self.assertEqual(cli_main(["--trip", str(trip_dir), "units", "--all"]), 0)

            # Write trip_summary.md, Day01_summary.md, unit descriptions, and public + [private] field notes
            desc_dir = trip_dir / "descriptions"
            (desc_dir / "trip_summary.md").write_text(
                "---\ntitle: \"Grand Canyon Hermit–Tonto Loop\"\ndates: \"Nov 22–23, 2026\"\ntags: [Grand Canyon, Tonto Trail]\n---\n\n"
                "## Intro\n\nStepping below the **South Rim** into *Tapeats Sandstone* country.\n\n"
                "## Outro\n\nUntil next year!\n",
                encoding="utf-8",
            )
            (desc_dir / "Day01_summary.md").write_text(
                "---\nday: Day01\ndate: 2026-11-22\ntitle: \"Rim to Santa Maria Spring\"\n---\n\n"
                "## Summary\n\nCrisp afternoon descent down the upper Hermit switchbacks.\n",
                encoding="utf-8",
            )
            (desc_dir / "Day01_01_descriptions.md").write_text(
                "---\nunit: Day01_01\ndate: 2026-11-22\ntitle: \"Hermit Switchbacks\"\n"
                "location: \"Hermit Trail\"\ntags: [Hermit Trail, Coconino Sandstone]\n---\n\n"
                "## Story\n\nDropping fast below Hermit's Rest.\n\n"
                "## Media\n\n"
                "- **#01** (`20261122_131500.jpg`): Looking northeast down Hermit Canyon.\n"
                "- **#02** (`20261122_133000_GPS Status.jpg`): GPS Status lock at the upper bench.\n",
                encoding="utf-8",
            )
            (desc_dir / "Day02_01_descriptions.md").write_text(
                "---\nunit: Day02_01\ndate: 2026-11-23\ntitle: \"Supai Traverse\"\n"
                "tags: [Supai Group]\n---\n\n"
                "## Story\n\nCruising the red bench with *Agave utahensis* stalks.\n\n"
                "## Media\n\n"
                "- **#01** (`20261123_083000.jpg`): Looking south-southeast across the bench.\n"
                "- **#02** (`20261123_084500.mp4`): Quick trail clip.\n",
                encoding="utf-8",
            )
            (trip_dir / "field_notes.md").write_text(
                "# Notes\n\n## Trip\n- Public trip-wide gear note.\n- [private] Secret personal note.\n\n"
                "## 2026-11-22\n- [13:20] Trailhead breeze felt great.\n- [13:25 | private] Private blister check.\n",
                encoding="utf-8",
            )

            # Place a fake static overview map card to verify WebP map transcoding
            maps_dir = trip_dir / "output" / "2026-11-22" / "_maps"
            maps_dir.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (640, 480), (40, 55, 75)).save(maps_dir / "Day01_overview_map.jpg", format="JPEG")

            # 1. Dry-run writes zero files
            j_dir = trip_dir / "output" / "_journal"
            self.assertEqual(cli_main(["--trip", str(trip_dir), "journal", "--all", "--dry-run"]), 0)
            self.assertFalse(j_dir.exists())

            # 2. Default build (`web` mode, privacy defaults -> ZERO field notes leaked)
            self.assertEqual(cli_main(["--trip", str(trip_dir), "journal", "--all"]), 0)
            self.assertTrue((j_dir / "index.html").is_file())
            self.assertTrue((j_dir / ".nojekyll").is_file())
            self.assertTrue((j_dir / "assets" / "vendor" / "leaflet.js").is_file())
            self.assertTrue((j_dir / "assets" / "app.js").is_file())
            self.assertTrue((j_dir / "media" / "maps" / "Day01_overview_map.webp").is_file())

            _JSGrammarValidator(_tokenize_js((j_dir / "data" / "trip_data.js").read_text(encoding="utf-8"))).parse_program()
            payload = _parse_window_cairn_trip(j_dir / "data" / "trip_data.js")
            self.assertEqual(payload["title"], "Grand Canyon Hermit–Tonto Loop")
            self.assertEqual(payload["stats"]["days"], 2)
            self.assertEqual(payload["stats"]["total_units"], 2)
            self.assertEqual(payload["stats"]["total_media"], 4)
            self.assertEqual(payload["trip_notes"], [])
            self.assertEqual(payload["days"][0]["units"][0]["notes"], [])

            # Verify GPS Status flag, bearings, video poster WebP, and stripped raw EXIF GPS on WebP output
            d1_media = payload["days"][0]["units"][0]["media"]
            self.assertFalse(d1_media[0]["is_gps_status"])
            self.assertEqual(d1_media[0]["bearing_deg"], 45.0)
            self.assertEqual(d1_media[0]["bearing_source"], "exif")
            self.assertTrue(d1_media[1]["is_gps_status"])

            d2_media = payload["days"][1]["units"][0]["media"]
            self.assertEqual(d2_media[0]["bearing_deg"], 157.5)
            self.assertEqual(d2_media[0]["bearing_source"], "caption")
            self.assertEqual(d2_media[1]["kind"], "video")
            self.assertTrue((j_dir / d2_media[1]["poster"]).is_file())

            full_webp = j_dir / d1_media[0]["full"]
            self.assertTrue(full_webp.is_file())
            with Image.open(full_webp) as w_im:
                self.assertEqual(w_im.format, "WEBP")
                w_exif = w_im.getexif()
                self.assertEqual(len(w_exif), 0)

            # 3. Second build uses incremental mtime cache; --include-notes includes public notes but still omits [private]
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                self.assertEqual(cli_main(["--trip", str(trip_dir), "journal", "--all", "--include-notes"]), 0)
            out_text = buf.getvalue()
            self.assertIn("0 encoded/copied", out_text)
            payload_notes = _parse_window_cairn_trip(j_dir / "data" / "trip_data.js")
            self.assertEqual(payload_notes["trip_notes"], ["Public trip-wide gear note."])
            self.assertEqual(len(payload_notes["days"][0]["units"][0]["notes"]), 1)
            self.assertNotIn("Secret", json.dumps(payload_notes))
            self.assertNotIn("blister", json.dumps(payload_notes))

            # 4. --media-mode link-local links full media relatively to ../2026-11-22/Day01_01/
            local_out = trip_dir / "output" / "_journal_local"
            self.assertEqual(
                cli_main(["--trip", str(trip_dir), "journal", "--all", "--media-mode", "link-local", "--out", str(local_out)]),
                0,
            )
            payload_local = _parse_window_cairn_trip(local_out / "data" / "trip_data.js")
            rel_full = payload_local["days"][0]["units"][0]["media"][0]["full"]
            self.assertTrue(rel_full.startswith("../2026-11-22/Day01_01/"))
            self.assertTrue((local_out / rel_full).resolve().is_file())

            # Verify default OpenGraph preview card (1200x630 EXIF-stripped JPEG) & relative og:image before host URL exists
            og_jpg = j_dir / "media" / "og_preview.jpg"
            self.assertTrue(og_jpg.is_file())
            with Image.open(og_jpg) as og_im:
                self.assertEqual(og_im.format, "JPEG")
                self.assertEqual(og_im.size, (1200, 630))
                self.assertEqual(len(og_im.getexif()), 0)
            html_default = (j_dir / "index.html").read_text(encoding="utf-8")
            self.assertIn('property="og:title" content="Grand Canyon Hermit–Tonto Loop"', html_default)
            self.assertIn('property="og:image" content="media/og_preview.jpg"', html_default)
            self.assertIn('name="twitter:card" content="summary_large_image"', html_default)
            self.assertNotIn('property="og:url"', html_default)
            self.assertIn("Stepping below the South Rim", html_default)

            # Verify --base-url and --og-image stamp absolute https:// OpenGraph & canonical tags
            self.assertEqual(
                cli_main([
                    "--trip",
                    str(trip_dir),
                    "journal",
                    "--all",
                    "--base-url",
                    "https://example.com/trips/grand-canyon-2026/",
                    "--og-image",
                    "20261123_083000.jpg",
                ]),
                0,
            )
            html_hosted = (j_dir / "index.html").read_text(encoding="utf-8")
            self.assertIn('<link rel="canonical" href="https://example.com/trips/grand-canyon-2026/">', html_hosted)
            self.assertIn('<meta property="og:url" content="https://example.com/trips/grand-canyon-2026/">', html_hosted)
            self.assertIn(
                '<meta property="og:image" content="https://example.com/trips/grand-canyon-2026/media/og_preview.jpg">',
                html_hosted,
            )
            self.assertIn(
                '<meta name="twitter:image" content="https://example.com/trips/grand-canyon-2026/media/og_preview.jpg">',
                html_hosted,
            )

            # 5. cairn status surfaces the compiled Journal site
            st_buf = io.StringIO()
            with patch("sys.stdout", st_buf):
                self.assertEqual(cli_main(["--trip", str(trip_dir), "status"]), 0)
            self.assertIn("Journal site :", st_buf.getvalue())
            self.assertIn("index.html", st_buf.getvalue())

    def test_mobile_header_dvh_touch_scrub_swipe_and_pane_autoswitch_assets(self) -> None:
        """Verify mobile 100dvh layout, collapsible filter drawer, touch elevation scrub, lightbox swipe & auto-switch."""
        assets_root = Path(__file__).resolve().parents[1] / "src" / "cairn_log" / "assets" / "journal"
        html_tpl = (assets_root / "index.html").read_text(encoding="utf-8")
        css_txt = (assets_root / "styles.css").read_text(encoding="utf-8")
        js_txt = (assets_root / "app.js").read_text(encoding="utf-8")

        self.assertIn("viewport-fit=cover", html_tpl)
        self.assertIn('id="mobile-filter-toggle"', html_tpl)
        self.assertIn('id="lb-stage"', html_tpl)

        self.assertIn("height: 100dvh;", css_txt)
        self.assertIn("env(safe-area-inset-bottom", css_txt)
        self.assertIn("touch-action: none;", css_txt)
        self.assertIn(".topbar.mobile-filters-open .topbar-actions", css_txt)

        self.assertIn("function isMobileViewport()", js_txt)
        self.assertIn("function setMobilePane(", js_txt)
        self.assertIn('eleCanvas.addEventListener("touchmove"', js_txt)
        self.assertIn('lbStageEl.addEventListener("touchend"', js_txt)


if __name__ == "__main__":
    unittest.main()
