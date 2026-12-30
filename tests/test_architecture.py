"""
cairn-log :: Architecture, Hygiene, Schema & Documentation Zero-Drift Tests
===========================================================================

Enforces all structural and static-hygiene invariants across the repository:
1. Strict 7-layer one-way acyclic DAG (``domain`` -> ``config`` ->
     ``adapters``/``services`` -> ``core`` -> ``renderers`` -> ``pipeline`` -> ``cli``)
2. ``< 700`` lines per Python module across ``src/cairn_log/`` and ``tests/``
3. Zero unused imports, zero unused function parameters, zero production
     ``assert`` statements, zero broad ``except Exception`` handlers, zero
     cross-object/cross-module ``_private`` accesses, substantive docstrings,
     zero evolutionary comments, and zero leaked personal IDs/timezones/stats
4. ``DEFAULT_CONFIG == config.yml``, all four ``docs/*.md`` guides linked from
     ``README.md``, 100% CLI flag coverage in ``docs/cli-reference.md``, 100%
     file-tree coverage in ``docs/configuration-and-schemas.md``, valid
     ``examples/*.example.yml``, and ES6 + JSDoc hygiene on ``assets/journal/*.js``
5. Configuration precedence, portable ``trip.lock.yml`` isolation across
     workstations, unknown-key/boolean validation, and active-trip workspace
     enforcement on trip-scoped commands
6. Layer 0 domain primitives: DST-aware timezone labels, exact ``24:00``
     midnight bounds, ISO-8601 UTC parsing, US 3DEP bounds, and Markdown helpers
"""

from __future__ import annotations

import ast
from datetime import datetime, timezone
from pathlib import Path
import re
import shutil
import tempfile
import unittest
from zoneinfo import ZoneInfo

from tests.helpers import REPO_ROOT

from cairn_log import USER_AGENT as PKG_USER_AGENT, __version__
from cairn_log.cli import iter_cli_command_specs
from cairn_log.config import DEFAULT_CONFIG, load_config, save_trip_lock
from cairn_log.core.field_notes import load_field_notes
from cairn_log.core.gpx_alignment import load_optional_waypoints
from cairn_log.domain.constants import PACKAGE_VERSION, STATIC_BASEMAP_CHOICES, USER_AGENT, normalize_static_basemap
from cairn_log.domain.geo import compute_framed_mercator_bounds, coords_in_us_3dep_bounds, extract_date_str
from cairn_log.domain.telemetry_models import iso_to_utc_ms, parse_iso_utc
from cairn_log.domain.time_windows import local_day_bounds_utc, parse_local_hhmm, parse_tz_window_spec, resolve_timezone
from cairn_log.domain.yaml_io import dump_yaml_text, load_yaml_file, parse_frontmatter_tags, parse_yaml_text, split_markdown_sections

KNOWN_SUBPACKAGES: frozenset[str] = frozenset({
    "domain", "config", "adapters", "services", "core", "renderers", "pipeline",
})

ALLOWED_LAYER_DEPS: dict[str, frozenset[str]] = {
    "pkg_root": frozenset({"pkg_root", "domain"}),
    "domain": frozenset({"domain"}),
    "config": frozenset({"domain", "config"}),
    "adapters": frozenset({"domain", "adapters"}),
    "services": frozenset({"domain", "services"}),
    "core": frozenset({"domain", "config", "adapters", "services", "core"}),
    "renderers": frozenset({"domain", "config", "adapters", "services", "core", "renderers"}),
    "pipeline": frozenset({"domain", "config", "adapters", "services", "core", "renderers"}),
    "cli": frozenset({"pkg_root", "config", "pipeline", "cli"}),
}

FORBIDDEN_LAYER_LIBS: dict[str, frozenset[str]] = {
    "pkg_root": frozenset({"gpxpy", "matplotlib", "numpy", "openpyxl", "PIL", "sqlite3", "urllib"}),
    "domain": frozenset({"gpxpy", "matplotlib", "numpy", "openpyxl", "PIL", "sqlite3", "urllib"}),
    "config": frozenset({"gpxpy", "matplotlib", "numpy", "openpyxl", "PIL", "sqlite3", "urllib"}),
    "adapters": frozenset({"gpxpy", "matplotlib", "openpyxl", "PIL", "sqlite3", "urllib"}),
    "services": frozenset({"gpxpy", "matplotlib", "openpyxl", "sqlite3"}),
    "core": frozenset({"matplotlib", "openpyxl", "urllib"}),
    "renderers": frozenset({"sqlite3", "urllib"}),
    "pipeline": frozenset({"csv", "gpxpy", "matplotlib", "numpy", "openpyxl", "PIL", "sqlite3", "urllib"}),
    "cli": frozenset({"csv", "gpxpy", "matplotlib", "numpy", "openpyxl", "PIL", "sqlite3", "urllib"}),
}


def classify_source_layer(pkg_rel: Path) -> str:
    """Classify ``src/cairn_log/<pkg_rel>`` into its architectural layer identifier."""
    if len(pkg_rel.parts) > 1:
        return pkg_rel.parts[0]
    return "cli" if pkg_rel.name == "cli.py" else "pkg_root"


def resolve_import_targets(
    node: ast.Import | ast.ImportFrom,
    pkg_rel: Path | None,
) -> tuple[list[str], bool]:
    """Resolve absolute or relative ``Import``/``ImportFrom`` AST nodes into module paths and escape flag."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names if alias.name], False
    if node.level == 0:
        if node.module == "cairn_log":
            return [f"cairn_log.{alias.name}" for alias in node.names if alias.name], False
        return ([node.module] if node.module else []), False
    if pkg_rel is None:
        return ([node.module] if node.module else []), False
    cur_pkg = ("cairn_log", *pkg_rel.parts[:-1])
    ascend = node.level - 1
    if ascend >= len(cur_pkg):
        return [], True
    base_pkg = ".".join(cur_pkg[: len(cur_pkg) - ascend])
    if node.module:
        return [f"{base_pkg}.{node.module}"], False
    return [f"{base_pkg}.{alias.name}" for alias in node.names if alias.name], False


def check_layer_imports_for_snippet(pkg_rel_posix: str, src_text: str) -> list[str]:
    """Validate 7-layer DAG and forbidden-library rules on ``src/cairn_log/<pkg_rel_posix>``."""
    pkg_rel = Path(pkg_rel_posix)
    rel = f"src/cairn_log/{pkg_rel.as_posix()}"
    layer = classify_source_layer(pkg_rel)
    tree = ast.parse(src_text, filename=rel)
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if isinstance(node, ast.ImportFrom) and node.module == "__future__":
                continue
            mod_names, escaped = resolve_import_targets(node, pkg_rel)
            if escaped:
                violations.append(f"RELATIVE_ESCAPE: {rel}:{node.lineno}")
            for mod_name in mod_names:
                root_lib = mod_name.split(".")[0]
                if layer in FORBIDDEN_LAYER_LIBS and root_lib in FORBIDDEN_LAYER_LIBS[layer]:
                    violations.append(f"FORBIDDEN_LIB: {rel}:{node.lineno} ({layer} imports {mod_name})")
                if mod_name.startswith("cairn_log."):
                    second = mod_name.split(".")[1]
                    dep_layer = "cli" if second == "cli" else (second if second in KNOWN_SUBPACKAGES else "pkg_root")
                    if layer in ALLOWED_LAYER_DEPS and dep_layer not in ALLOWED_LAYER_DEPS[layer]:
                        violations.append(f"DAG_LEAK: {rel}:{node.lineno} ({layer} -> {mod_name})")
    return violations

FORBIDDEN_PERSONAL_TOKENS: tuple[str, ...] = (
    "H50" + "74", "BA" + "7B", "SM-" + "S938U", "SM-" + "S908U",
    "SM-" + "N960U", "garmin_" + "fenix9", "America/" + "Chicago", "America/" + "Phoenix",
)

EVOLUTIONARY_RE = re.compile(
    r"\b(" + "|".join(["previ" + "ously", "leg" + "acy", r"Phase\s+[123]", r"Tier\s+3"]) + r")\b",
    re.IGNORECASE,
)


class TestArchitectureAndDrift(unittest.TestCase):
    """Static AST hygiene, 7-layer DAG, config schema, domain primitive, and doc drift suite."""

    def test_seven_layer_dag_module_size_and_ast_hygiene(self) -> None:
        """Verify 7-layer DAG imports, < 700 lines/module, docstrings, and zero AST hygiene violations."""
        src_py = sorted((REPO_ROOT / "src" / "cairn_log").rglob("*.py"))
        test_py = sorted((REPO_ROOT / "tests").rglob("*.py"))
        self.assertGreaterEqual(len(src_py), 50)

        violations: list[str] = []

        for py_path in [*src_py, *test_py]:
            rel = py_path.relative_to(REPO_ROOT).as_posix()
            is_src = py_path in src_py
            src_text = py_path.read_text(encoding="utf-8")
            lines = src_text.splitlines()

            if len(lines) >= 700:
                violations.append(f"LINE_LIMIT: {rel} has {len(lines)} lines (must be < 700)")

            for line_no, line in enumerate(lines, start=1):
                if EVOLUTIONARY_RE.search(line):
                    violations.append(f"EVOLUTIONARY_COMMENT: {rel}:{line_no}: {line.strip()}")

            tree = ast.parse(src_text, filename=rel)
            mod_doc = ast.get_docstring(tree)
            if not mod_doc or len(mod_doc.strip()) < 15:
                violations.append(f"THIN_MODULE_DOC: {rel}")

            pkg_rel: Path | None = None
            layer = "tests"
            if is_src:
                pkg_rel = py_path.relative_to(REPO_ROOT / "src" / "cairn_log")
                layer = classify_source_layer(pkg_rel)

            if layer == "pipeline" and "__main__" in src_text:
                for node in tree.body:
                    if isinstance(node, ast.If) and "__main__" in ast.unparse(node.test):
                        violations.append(f"STANDALONE_MAIN_IN_PIPELINE: {rel}:{node.lineno}")

            exported_all: set[str] = set()
            for node in tree.body:
                if isinstance(node, ast.Assign):
                    for tgt in node.targets:
                        if isinstance(tgt, ast.Name) and tgt.id == "__all__" and isinstance(node.value, (ast.List, ast.Tuple)):
                            for elt in node.value.elts:
                                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                                    exported_all.add(elt.value)

            used_names: set[str] = set(exported_all)
            imported_bindings: list[tuple[str, int]] = []

            for node in ast.walk(tree):
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                    used_names.add(node.id)

                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    if isinstance(node, ast.ImportFrom) and node.module == "__future__":
                        continue

                    # Check cross-module private `_name` imports
                    for alias in node.names:
                        if alias.name.startswith("_") and not alias.name.startswith("__"):
                            violations.append(f"PRIVATE_IMPORT: {rel}:{node.lineno} imports '{alias.name}'")

                    # Check 7-layer DAG (including relative imports) and forbidden libraries
                    mod_names, escaped = resolve_import_targets(node, pkg_rel)
                    if escaped:
                        violations.append(f"RELATIVE_ESCAPE: {rel}:{node.lineno}")
                    for mod_name in mod_names:
                        root_lib = mod_name.split(".")[0]
                        if layer in FORBIDDEN_LAYER_LIBS and root_lib in FORBIDDEN_LAYER_LIBS[layer]:
                            violations.append(f"FORBIDDEN_LIB: {rel}:{node.lineno} ({layer} imports {mod_name})")
                        if is_src and mod_name.startswith("cairn_log."):
                            second = mod_name.split(".")[1]
                            dep_layer = (
                                "cli" if second == "cli" else (second if second in KNOWN_SUBPACKAGES else "pkg_root")
                            )
                            if layer in ALLOWED_LAYER_DEPS and dep_layer not in ALLOWED_LAYER_DEPS[layer]:
                                violations.append(f"DAG_LEAK: {rel}:{node.lineno} ({layer} -> {mod_name})")

                    if py_path.name != "__init__.py":
                        for alias in node.names:
                            bound = (alias.asname or alias.name).split(".")[0]
                            imported_bindings.append((bound, node.lineno))

                if is_src and isinstance(node, ast.Assert):
                    violations.append(f"PROD_ASSERT: {rel}:{node.lineno}")

                if isinstance(node, ast.ExceptHandler):
                    if node.type is None:
                        violations.append(f"BARE_EXCEPT: {rel}:{node.lineno}")
                    elif isinstance(node, ast.Name) and node.type.id in ("Exception", "BaseException"):
                        violations.append(f"BROAD_EXCEPT: {rel}:{node.lineno} ({node.type.id})")

                if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    if not node.name.startswith("__"):
                        doc = ast.get_docstring(node)
                        if not doc or len(doc.strip()) < 10:
                            violations.append(f"MISSING_DOC: {rel}:{node.lineno} {node.name}")

                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    fn_loads = {
                        sub.id
                        for sub in ast.walk(node)
                        if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load)
                    }
                    all_args = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
                    if node.args.vararg:
                        all_args.append(node.args.vararg)
                    if node.args.kwarg:
                        all_args.append(node.args.kwarg)
                    for arg in all_args:
                        if arg.arg not in ("self", "cls") and not arg.arg.startswith("_") and arg.arg not in fn_loads:
                            violations.append(f"UNUSED_PARAM: {rel}:{node.lineno} {node.name}({arg.arg})")

                if isinstance(node, ast.Attribute) and node.attr.startswith("_") and not node.attr.startswith("__"):
                    if not (isinstance(node.value, ast.Name) and node.value.id in ("self", "cls")):
                        violations.append(f"PRIVATE_ATTR_ACCESS: {rel}:{node.lineno} .{node.attr}")

            for bound_name, lineno in imported_bindings:
                if bound_name not in used_names:
                    violations.append(f"UNUSED_IMPORT: {rel}:{lineno} '{bound_name}'")

        self.assertEqual(violations, [], "\n".join(violations))

    def test_zero_personal_hardware_timezones_or_stats_in_tracked_files(self) -> None:
        """Verify zero personal device IDs, personal home timezones, or personal brand tokens in tracked files."""
        tracked_files: list[Path] = [
            REPO_ROOT / "README.md",
            REPO_ROOT / "config.yml",
            REPO_ROOT / "pyproject.toml",
            REPO_ROOT / "requirements.txt",
            REPO_ROOT / "cairn.py",
            *sorted((REPO_ROOT / "docs").glob("*.md")),
            *sorted((REPO_ROOT / "examples").glob("*")),
            *sorted((REPO_ROOT / "src").rglob("*")),
            *sorted((REPO_ROOT / "tests").rglob("*.py")),
        ]
        leaks: list[str] = []
        for fpath in tracked_files:
            if not fpath.is_file() or "__pycache__" in fpath.parts:
                continue
            text = fpath.read_text(encoding="utf-8", errors="replace")
            low = text.lower()
            for tok in FORBIDDEN_PERSONAL_TOKENS:
                if tok.lower() in low:
                    leaks.append(f"{fpath.relative_to(REPO_ROOT)}: contains {tok!r}")
        self.assertEqual(leaks, [], "\n".join(leaks))

    def test_schema_cli_examples_and_docs_zero_drift(self) -> None:
        """Verify config.yml == DEFAULT_CONFIG, valid examples/*.yml, README doc links, and CLI & file-tree coverage."""
        disk_cfg = load_yaml_file(REPO_ROOT / "config.yml")
        self.assertEqual(disk_cfg, DEFAULT_CONFIG)
        self.assertEqual(disk_cfg["trip"]["timezone"], "UTC")
        self.assertIsNone(disk_cfg["trip"]["default_days"])
        self.assertNotIn("shared_weather_dir", disk_cfg["paths"])
        self.assertNotIn("shared_biometrics_dir", disk_cfg["paths"])

        expected_examples = (
            "Day01_01_descriptions.example.md",
            "Day01_summary.example.md",
            "athlete_profile.example.yml",
            "field_notes.example.md",
            "food_catalog.example.yml",
            "fuel_log.example.yml",
            "sources.example.yml",
            "timezone_windows.example.yml",
            "trip.example.yml",
            "trip_summary.example.md",
            "user.example.yml",
            "waypoints.example.csv",
        )
        all_example_files = sorted(p.name for p in (REPO_ROOT / "examples").iterdir() if p.is_file())
        self.assertEqual(tuple(all_example_files), expected_examples)
        example_files = sorted((REPO_ROOT / "examples").glob("*.example.yml"))
        for ex in example_files:
            parsed = load_yaml_file(ex)
            self.assertIsInstance(parsed, dict, f"Invalid YAML dict in {ex.name}")

        fn_example = REPO_ROOT / "examples" / "field_notes.example.md"
        wpt_example = REPO_ROOT / "examples" / "waypoints.example.csv"
        self.assertTrue(fn_example.is_file())
        self.assertTrue(wpt_example.is_file())
        ex_book = load_field_notes(fn_example)
        self.assertEqual(ex_book.skipped_headings, ())
        self.assertGreaterEqual(ex_book.total_notes, 6)
        self.assertGreaterEqual(ex_book.private_count, 2)
        ex_wpt_warns: list[str] = []
        ex_wpts = load_optional_waypoints(wpt_example, warnings_out=ex_wpt_warns)
        self.assertEqual(ex_wpt_warns, [])
        self.assertEqual(len(ex_wpts), 4)

        # Verify user.example.yml and trip.example.yml pass strict load_config validation
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy2(REPO_ROOT / "config.yml", root / "config.yml")
            (root / "shared").mkdir()
            shutil.copy2(REPO_ROOT / "examples" / "user.example.yml", root / "shared" / "user.yml")
            ex_trip = root / "trips" / "2026-08_example"
            ex_trip.mkdir(parents=True)
            shutil.copy2(REPO_ROOT / "examples" / "trip.example.yml", ex_trip / "trip.yml")
            ex_cfg = load_config(root / "config.yml", require_trip=True)
            self.assertEqual(ex_cfg.trip_slug, "2026-08_example")

        readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        expected_doc_guides = (
            "cli-reference.md",
            "configuration-and-schemas.md",
            "storytelling-workflow.md",
            "telemetry-and-energy.md",
        )
        doc_files = sorted((REPO_ROOT / "docs").glob("*.md"))
        self.assertEqual(
            tuple(doc_path.name for doc_path in doc_files),
            expected_doc_guides,
            "Expected all four Markdown guides under docs/",
        )
        for doc_path in doc_files:
            rel_doc = doc_path.relative_to(REPO_ROOT).as_posix()
            self.assertIsNotNone(
                re.search(rf"\]\((?:\./)?{re.escape(rel_doc)}(?:#[^)\s]+)?\)", readme_text),
                f"Documentation guide {rel_doc} is not linked from README.md",
            )
        for ex_name in expected_examples:
            self.assertIn(f"](examples/{ex_name})", readme_text, f"examples/{ex_name} not linked in README.md")

        cli_doc_text = (REPO_ROOT / "docs" / "cli-reference.md").read_text(encoding="utf-8")
        cfg_doc_text = (REPO_ROOT / "docs" / "configuration-and-schemas.md").read_text(encoding="utf-8")
        story_doc_text = (REPO_ROOT / "docs" / "storytelling-workflow.md").read_text(encoding="utf-8")
        self.assertIn("## Two Interlocking Workflows", readme_text)
        self.assertIn("## Two Interlocking Workflows", story_doc_text)
        for required_prompt_heading in (
            "#### Prompt 1: Suggested Initial Drafting Prompt",
            "#### Prompt 2: Suggested Post-Chat Field Notes Harvest Prompt",
            "#### Prompt 3: Suggested Whole-Trip Editorial Audit Prompt",
            "#### Prompt 4: Suggested Recursive Deep De-AI Follow-Up Prompt",
            "#### Prompt 5: Suggested Day Summaries & Trip Intro/Outro Prompt",
        ):
            self.assertIn(required_prompt_heading, story_doc_text)

        global_flags, cmd_specs = iter_cli_command_specs()
        self.assertEqual(len(cmd_specs), 18)
        for g_flag in global_flags:
            self.assertIn(f"`{g_flag}`", cli_doc_text)

        for spec in cmd_specs:
            self.assertIn(f"`cairn {spec.name}`", readme_text)

        for sec_name in DEFAULT_CONFIG:
            self.assertIn(f"`{sec_name}`", cfg_doc_text)

        for src_file in sorted((REPO_ROOT / "src" / "cairn_log").rglob("*")):
            if src_file.is_file() and "__pycache__" not in src_file.parts:
                rel_posix = src_file.relative_to(REPO_ROOT).as_posix()
                self.assertIn(f"`{rel_posix}`", cfg_doc_text)

        # Verify every static basemap preset token advertised for `cairn maps` normalizes into STATIC_BASEMAP_CHOICES
        for preset_tok in ("esri_topo_hybrid", "Esri.TopoHybrid", "usgs_imagery_topo", "usgs_topo", "esri_hybrid", "opentopomap", "opentopo", "offline_grid"):
            self.assertIn(normalize_static_basemap(preset_tok), STATIC_BASEMAP_CHOICES)

        # Verify every `<section>.<key>` config reference across README.md and docs/*.md matches DEFAULT_CONFIG
        valid_cfg_keys: set[str] = set()
        for sec_k, sec_v in DEFAULT_CONFIG.items():
            if isinstance(sec_v, dict):
                for fld_k, fld_v in sec_v.items():
                    valid_cfg_keys.add(f"{sec_k}.{fld_k}")
                    if isinstance(fld_v, dict):
                        for sub_k in fld_v:
                            valid_cfg_keys.add(f"{sec_k}.{fld_k}.{sub_k}")
        file_exts = (".py", ".yml", ".yaml", ".md", ".csv", ".json", ".js", ".css", ".sqlite", ".xlsx", ".jpg", ".png", ".webp", ".gpx", ".lock")
        bad_doc_keys: list[str] = []
        for md_path in (REPO_ROOT / "README.md", *doc_files):
            md_rel = md_path.relative_to(REPO_ROOT).as_posix()
            for code_span in re.findall(r"`([^`]+)`", md_path.read_text(encoding="utf-8")):
                if "/" in code_span or " " in code_span:
                    continue
                for match in re.finditer(r"\b([a-z_]+)\.([a-z_][a-z0-9_.*]*)\b", code_span):
                    sec_tok, rest_tok = match.group(1), match.group(2)
                    if sec_tok not in DEFAULT_CONFIG or rest_tok == "*" or any(code_span.endswith(ext) for ext in file_exts):
                        continue
                    cand_key = f"{sec_tok}.{rest_tok}"
                    if cand_key not in valid_cfg_keys:
                        bad_doc_keys.append(f"{md_rel}: unknown config key `{cand_key}`")
        self.assertEqual(bad_doc_keys, [], "\n".join(bad_doc_keys))

    def test_frontend_cairn_map_naming_es6_and_jsdoc_coverage(self) -> None:
        """Verify vendor/leaflet.* is gone and cairn_map.js + app.js use ES6 const/let and 100% JSDoc."""
        assets_dir = REPO_ROOT / "src" / "cairn_log" / "assets" / "journal"
        self.assertFalse((assets_dir / "vendor").exists())
        for expected in ("index.html", "styles.css", "cairn_map.css", "cairn_map.js", "app.js"):
            fpath = assets_dir / expected
            self.assertTrue(fpath.is_file(), f"Missing frontend asset {expected}")
            txt = fpath.read_text(encoding="utf-8")
            self.assertNotIn("leaflet", txt.lower(), f"Stale leaflet token in {expected}")
            self.assertNotIn("1.9.4", txt, f"Spoofed version token in {expected}")

        fn_pattern = re.compile(
            r"^\s*(?:function\s+([A-Za-z0-9_$]+)\s*\(|([A-Za-z0-9_$]+\.prototype\.[A-Za-z0-9_$]+)\s*=\s*function\b)"
        )
        for js_name in ("cairn_map.js", "app.js"):
            js_text = (assets_dir / js_name).read_text(encoding="utf-8")
            self.assertIsNone(re.search(r"\bvar\s+", js_text), f"ES5 'var' found in {js_name}")
            js_lines = js_text.splitlines()
            for idx, line in enumerate(js_lines):
                match = fn_pattern.match(line)
                if match:
                    sym = match.group(1) or match.group(2)
                    prev = js_lines[idx - 1].strip() if idx > 0 else ""
                    self.assertTrue(
                        prev.endswith("*/"),
                        f"Missing JSDoc /** ... */ immediately above {sym} at {js_name}:{idx + 1}",
                    )

    def test_three_tier_config_precedence_portable_lock_and_require_trip(self) -> None:
        """Verify config precedence, trip.lock.yml workstation isolation, alias normalization, and strict validation."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.yml").write_text((REPO_ROOT / "config.yml").read_text(encoding="utf-8"), encoding="utf-8")
            (root / "shared").mkdir()
            (root / "trips").mkdir()

            # Trip-scoped commands (require_trip=True) raise ValueError when no trip workspace exists
            with self.assertRaises(ValueError):
                load_config(root / "config.yml", require_trip=True)

            # Global commands (require_trip=False) load without an active trip
            global_cfg = load_config(root / "config.yml", require_trip=False)
            self.assertIsNone(global_cfg.trip_root)
            self.assertEqual(global_cfg.trip.timezone, "UTC")

            # Tier 2: shared/user.yml overrides config.yml and normalizes 'opentopo' alias
            host1_exif = (root / "custom_workstation" / "exiftool").resolve()
            host2_exif = (root / "second_host" / "exiftool").resolve()
            user_yml = root / "shared" / "user.yml"
            user_yml.write_text(
                "trip:\n  timezone: \"America/Denver\"\nmaps:\n  basemap: \"opentopo\"\n"
                "journal:\n  default_basemap: \"usgs_topo\"\n"
                f"paths:\n  exiftool_path: \"{host1_exif.as_posix()}\"\n",
                encoding="utf-8",
            )
            alias_cfg = load_config(root / "config.yml", require_trip=False)
            self.assertEqual(alias_cfg.maps.basemap, "opentopomap")
            self.assertEqual(alias_cfg.journal.default_basemap, "USGS.USTopo")

            trip_dir = root / "trips" / "2026-09_ridge-walk"
            trip_dir.mkdir(parents=True)
            (trip_dir / "trip.yml").write_text(
                "maps:\n  basemap: \"usgs_topo\"\nweather:\n  enabled: \"false\"\n",
                encoding="utf-8",
            )

            resolved = load_config(root / "config.yml", require_trip=True)
            self.assertEqual(resolved.trip_slug, "2026-09_ridge-walk")
            self.assertEqual(resolved.trip.timezone, "America/Denver")
            self.assertEqual(resolved.trip.tz_label, "MDT")
            self.assertEqual(resolved.maps.basemap, "usgs_topo")
            self.assertFalse(resolved.weather.enabled)

            # Save portable trip.lock.yml and verify host paths are stripped
            lock_path = save_trip_lock(resolved, "archive")
            self.assertTrue(lock_path.is_file())
            lock_text = lock_path.read_text(encoding="utf-8")
            self.assertNotIn("custom_workstation", lock_text)
            self.assertNotIn("credentials_path", lock_text)
            self.assertNotIn("shared_telemetry_db", lock_text)

            # Simulate opening the archived trip on a second workstation WITH its own shared/user.yml:
            # trip.lock.yml must preserve the archived trip's timezone while retaining the host's exiftool_path!
            user_yml.write_text(
                "trip:\n  timezone: \"America/New_York\"\n"
                f"paths:\n  exiftool_path: \"{host2_exif.as_posix()}\"\n",
                encoding="utf-8",
            )
            on_second_host = load_config(root / "config.yml", trip="2026-09_ridge-walk", require_trip=True)
            self.assertEqual(on_second_host.trip.timezone, "America/Denver")
            self.assertEqual(on_second_host.paths.exiftool_path, host2_exif)

            # Remove shared/user.yml (standalone NAS archive on a clean machine)
            user_yml.unlink()
            from_lock = load_config(root / "config.yml", trip="2026-09_ridge-walk", require_trip=True)
            self.assertEqual(from_lock.trip.timezone, "America/Denver")
            self.assertEqual(from_lock.maps.basemap, "usgs_topo")

            # Verify strict rejection of unknown nested keys, invalid basemaps, and non-boolean strings
            for bad_yaml in (
                "trip:\n  tz: \"UTC\"\n",
                "maps:\n  base_map: \"usgs_topo\"\n",
                "maps:\n  basemap: \"nonexistent_basemap\"\n",
                "weather:\n  enabled: \"not_a_boolean\"\n",
                "telemetry:\n  ele_smooth_window: true\n",
            ):
                (trip_dir / "trip.yml").write_text(bad_yaml, encoding="utf-8")
                with self.assertRaises(ValueError, msg=f"Expected ValueError for:\n{bad_yaml}"):
                    load_config(root / "config.yml", trip="2026-09_ridge-walk", require_trip=True)

    def test_domain_primitives_dst_tz_labels_and_24h_windows(self) -> None:
        """Verify Layer 0 constants, ISO UTC parser, US 3DEP bounds, Markdown helpers, DST tz_label, and 24:00 bounds."""
        self.assertEqual(__version__, PACKAGE_VERSION)
        self.assertEqual(PKG_USER_AGENT, USER_AGENT)

        # Unified ISO-8601 and epoch UTC parser
        dt_z = parse_iso_utc("2026-08-10T14:30:00Z")
        dt_off = parse_iso_utc("2026-08-10T08:30:00-06:00")
        self.assertEqual(dt_z, datetime(2026, 8, 10, 14, 30, tzinfo=timezone.utc))
        self.assertEqual(dt_off, dt_z)
        self.assertEqual(parse_iso_utc(1_786_372_200_000), dt_z)
        self.assertEqual(parse_iso_utc("1786372200"), dt_z)
        self.assertIsNone(parse_iso_utc(None))
        self.assertIsNone(parse_iso_utc("not-a-timestamp"))
        with self.assertRaises(ValueError):
            iso_to_utc_ms("not-a-timestamp")

        # US 3DEP / GNIS coverage bounds
        self.assertTrue(coords_in_us_3dep_bounds([(36.06, -112.14), (64.84, -147.72)]))
        self.assertTrue(coords_in_us_3dep_bounds([(20.71, -156.25)]))
        self.assertTrue(coords_in_us_3dep_bounds([(18.22, -66.59)]))
        self.assertFalse(coords_in_us_3dep_bounds([]))
        self.assertFalse(coords_in_us_3dep_bounds([(46.57, 7.98)]))

        # Shared Markdown section splitter & frontmatter tag parser
        secs = split_markdown_sections("Lead line\n## Story\nTrail prose.\n## Media Captions\n- item 1")
        self.assertEqual(secs["_preamble"], ["Lead line"])
        self.assertEqual(secs["story"], ["Trail prose."])
        self.assertEqual(secs["media captions"], ["- item 1"])
        self.assertEqual(parse_frontmatter_tags({"tags": ["#alpine", " ridge ", ""]}), ["#alpine", "ridge"])
        self.assertEqual(parse_frontmatter_tags({"tags": "canyon, desert"}), ["canyon", "desert"])

        # Exact 24:00 midnight bounds on standard 24h and 25h DST fall-back days
        denver = ZoneInfo("America/Denver")
        end_std = parse_local_hhmm("2026-08-10", "24:00", denver)
        self.assertEqual(end_std, datetime(2026, 8, 11, 0, 0, tzinfo=denver))
        w0_std, w1_std = local_day_bounds_utc("2026-08-10", denver)
        self.assertEqual((w1_std - w0_std).total_seconds(), 24 * 3600.0)
        w0_dst, w1_dst = local_day_bounds_utc("2026-11-01", denver)
        self.assertEqual((w1_dst - w0_dst).total_seconds(), 25 * 3600.0)
        self.assertEqual(parse_local_hhmm("2026-11-01", "24:00", denver).astimezone(timezone.utc), w1_dst)

        # Date-aware summer MDT vs. autumn/winter MST timezone abbreviations
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy2(REPO_ROOT / "config.yml", root / "config.yml")
            aug_dir = root / "trips" / "2026-08_alpine-loop"
            nov_dir = root / "trips" / "2026-11-22_canyon-trek"
            aug_dir.mkdir(parents=True)
            nov_dir.mkdir(parents=True)
            (aug_dir / "trip.yml").write_text('trip:\n  timezone: "America/Denver"\n', encoding="utf-8")
            (nov_dir / "trip.yml").write_text('trip:\n  timezone: "America/Denver"\n', encoding="utf-8")

            aug_cfg = load_config(root / "config.yml", trip="2026-08_alpine-loop", require_trip=True)
            nov_cfg = load_config(root / "config.yml", trip="2026-11-22_canyon-trek", require_trip=True)
            self.assertEqual(aug_cfg.trip.tz_label, "MDT")
            self.assertEqual(nov_cfg.trip.tz_label, "MST")

    def test_yaml_fallback_dates_dst_spring_offsets_and_config_guards(self) -> None:
        """Verify YAML backslash/drive/flow parsing, calendar dates, spring-forward DST, and config bounds."""
        win_obj = {"dir": r"C:\new_photos\tab\test", "note": r"literal \n token"}
        self.assertEqual(parse_yaml_text(dump_yaml_text(win_obj)), win_obj)
        parsed_flow = parse_yaml_text(
            'date_range: {start: "2026-08-10", end: "2026-08-14"}\n'
            'tags: ["canyon, rim", "alpine: high"]\n'
            '"08:00": "Trailhead"\n'
            "directories:\n  - C:/Users/alice/Photos/2026-08-10\n  - https://example.org/archive\n"
        )
        self.assertEqual(parsed_flow["date_range"], {"start": "2026-08-10", "end": "2026-08-14"})
        self.assertEqual(parsed_flow["tags"], ["canyon, rim", "alpine: high"])
        self.assertEqual(parsed_flow["08:00"], "Trailhead")
        self.assertEqual(parsed_flow["directories"], ["C:/Users/alice/Photos/2026-08-10", "https://example.org/archive"])

        self.assertIsNone(extract_date_str("IMG_20260231_120000.jpg"))
        self.assertIsNone(extract_date_str("2025-02-29_nonleap.gpx"))
        self.assertEqual(extract_date_str("2024-02-29_leap.gpx"), "2024-02-29")
        self.assertEqual(extract_date_str("batch_20260001_20260810.gpx"), "2026-08-10")
        b_neg = compute_framed_mercator_bounds([(-112.14, 36.06)], -1.5, 0.1, 0.2)
        self.assertGreater(min(b_neg[1] - b_neg[0], b_neg[3] - b_neg[2]), 0.0)

        denver = ZoneInfo("America/Denver")
        spring_utcs = [
            parse_local_hhmm("2026-03-08", tok, denver).astimezone(timezone.utc)
            for tok in ("01:45", "01:59:59", "02:00", "02:30", "02:59:59", "03:00", "03:15")
        ]
        self.assertEqual(spring_utcs, sorted(spring_utcs))
        s0 = parse_local_hhmm("2026-03-08", "02:30", denver).astimezone(timezone.utc)
        s1 = parse_local_hhmm("2026-03-08", "03:15", denver).astimezone(timezone.utc)
        self.assertEqual((s1 - s0).total_seconds(), 900.0)
        self.assertEqual(parse_local_hhmm("2026-03-08", "02:15", denver), parse_local_hhmm("2026-03-08", "02:45", denver))
        self.assertEqual(
            resolve_timezone("UTC+25:00", fallback_offset_hours=-7.0).utcoffset(None),
            datetime(2026, 1, 1, tzinfo=denver).utcoffset(),
        )
        for bad_spec in ("2026-08-10..2026-08-12=UTC-07:99", "2026-08-10..2026-08-12=UTC+25:00"):
            with self.assertRaises(ValueError):
                parse_tz_window_spec(bad_spec)

        for bad_epoch in (float("nan"), float("inf"), float("-inf"), "99999999999999999999"):
            self.assertIsNone(parse_iso_utc(bad_epoch))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy2(REPO_ROOT / "config.yml", root / "config.yml")
            t_dir = root / "trips" / "2026-08_cfg-guards"
            t_dir.mkdir(parents=True)
            for invalid_cfg in (
                "energy:\n  tef_fraction: .nan\n",
                "telemetry:\n  moving_speed_min_mph: .inf\n",
                "trip:\n  fallback_utc_offset_hours: 30.0\n",
                'maps:\n  contour_color: "#GGGGGG"\n',
                "biometrics:\n  glucose_low_mg_dl: 190.0\n  glucose_high_mg_dl: 180.0\n",
                "story_units:\n  target_min_items: 12\n  max_items_per_unit: 8\n",
            ):
                (t_dir / "trip.yml").write_text(invalid_cfg, encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_config(root / "config.yml", trip="2026-08_cfg-guards", require_trip=True)

    def test_ast_ratchet_catches_relative_upward_and_forbidden_layer_imports(self) -> None:
        """Verify AST layer checker flags relative upward leaks, services->config, and forbidden cli/pipeline libs."""
        v_rel = check_layer_imports_for_snippet("domain/geo.py", "from ..pipeline import tagger\n")
        self.assertTrue(any("DAG_LEAK" in v for v in v_rel), v_rel)

        v_esc = check_layer_imports_for_snippet("domain/geo.py", "from ...outside import helper\n")
        self.assertTrue(any("RELATIVE_ESCAPE" in v for v in v_esc), v_esc)

        v_svc_cfg = check_layer_imports_for_snippet("services/ors_routing.py", "from cairn_log.config import CairnConfig\n")
        self.assertTrue(any("DAG_LEAK" in v for v in v_svc_cfg), v_svc_cfg)

        v_cli = check_layer_imports_for_snippet("cli.py", "import matplotlib\nfrom cairn_log.renderers import charts\n")
        self.assertTrue(any("FORBIDDEN_LIB" in v for v in v_cli), v_cli)
        self.assertTrue(any("DAG_LEAK" in v for v in v_cli), v_cli)

        v_root = check_layer_imports_for_snippet("__init__.py", "import PIL\nfrom cairn_log.core import gpx_io\n")
        self.assertTrue(any("FORBIDDEN_LIB" in v for v in v_root), v_root)
        self.assertTrue(any("DAG_LEAK" in v for v in v_root), v_root)

        v_pipe = check_layer_imports_for_snippet("pipeline/maps.py", "import sqlite3, urllib.request, PIL, gpxpy\n")
        self.assertEqual(len([v for v in v_pipe if "FORBIDDEN_LIB" in v]), 4, v_pipe)

if __name__ == "__main__":
    unittest.main()
