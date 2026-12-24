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
  4. ``DEFAULT_CONFIG == config.yml``, 100% CLI flag coverage in
     ``docs/cli-reference.md``, 100% file-tree coverage in
     ``docs/configuration-and-schemas.md``, valid ``examples/*.example.yml``,
     and ES6 + JSDoc hygiene on ``assets/journal/*.js``
  5. 3-tier configuration precedence, portable ``trip.lock.yml`` fallback, and
     clean-cut removal of Era-1 root ``data/`` fallbacks
"""

from __future__ import annotations

import ast
from pathlib import Path
import re
import tempfile
import unittest

from tests.helpers import REPO_ROOT

from cairn_log.cli import iter_cli_command_specs
from cairn_log.config import (
    DEFAULT_CONFIG,
    load_config,
    save_trip_lock,
)
from cairn_log.domain.yaml_io import load_yaml_file

ALLOWED_LAYER_DEPS: dict[str, frozenset[str]] = {
    "domain": frozenset({"domain"}),
    "config": frozenset({"domain", "config"}),
    "adapters": frozenset({"domain", "adapters"}),
    "services": frozenset({"domain", "config", "adapters", "services"}),
    "core": frozenset({"domain", "config", "adapters", "services", "core"}),
    "renderers": frozenset({"domain", "config", "adapters", "services", "core", "renderers"}),
    "pipeline": frozenset({"domain", "config", "adapters", "services", "core", "renderers"}),
}

FORBIDDEN_LAYER_LIBS: dict[str, frozenset[str]] = {
    "domain": frozenset({"matplotlib", "openpyxl", "PIL", "sqlite3"}),
    "config": frozenset({"matplotlib", "openpyxl", "PIL", "sqlite3"}),
    "adapters": frozenset({"matplotlib", "openpyxl", "PIL"}),
    "services": frozenset({"matplotlib", "openpyxl"}),
    "core": frozenset({"matplotlib", "openpyxl"}),
}

FORBIDDEN_PERSONAL_TOKENS: tuple[str, ...] = (
    "H50" + "74",
    "BA" + "7B",
    "SM-" + "S938U",
    "SM-" + "S908U",
    "SM-" + "N960U",
    "garmin_" + "fenix9",
    "America/" + "Chicago",
    "America/" + "Phoenix",
    "Rec" + "Pak",
    "win" + "get",
)

EVOLUTIONARY_RE = re.compile(
    r"\b(" + "|".join(["previ" + "ously", "leg" + "acy", r"Phase\s+[123]", r"Tier\s+3"]) + r")\b",
    re.IGNORECASE,
)


class TestArchitectureAndDrift(unittest.TestCase):
    """Static AST hygiene, 7-layer DAG, config schema, and documentation drift suite."""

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

            layer = "tests"
            if is_src:
                pkg_rel = py_path.relative_to(REPO_ROOT / "src" / "cairn_log")
                layer = pkg_rel.parts[0] if len(pkg_rel.parts) > 1 else "root"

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

                    # Check 7-layer DAG and forbidden UI/plotting libraries
                    mod_names = (
                        [node.module]
                        if isinstance(node, ast.ImportFrom) and node.module
                        else [a.name for a in node.names]
                    )
                    for mod_name in mod_names:
                        root_lib = mod_name.split(".")[0]
                        if layer in FORBIDDEN_LAYER_LIBS and root_lib in FORBIDDEN_LAYER_LIBS[layer]:
                            violations.append(f"FORBIDDEN_LIB: {rel}:{node.lineno} ({layer} imports {mod_name})")
                        if is_src and mod_name.startswith("cairn_log."):
                            parts = mod_name.split(".")
                            if len(parts) >= 2:
                                dep_layer = parts[1]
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
        """Verify zero personal device IDs, personal home timezones, or Windows-only hints in tracked files."""
        tracked_files: list[Path] = [
            REPO_ROOT / "README.md",
            REPO_ROOT / "config.yml",
            REPO_ROOT / "pyproject.toml",
            REPO_ROOT / "requirements.txt",
            REPO_ROOT / "cairn.py",
            *sorted((REPO_ROOT / "docs").glob("*.md")),
            *sorted((REPO_ROOT / "examples").glob("*.yml")),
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
        """Verify config.yml == DEFAULT_CONFIG, valid examples/*.yml, and 100% CLI & file-tree docs coverage."""
        disk_cfg = load_yaml_file(REPO_ROOT / "config.yml")
        self.assertEqual(disk_cfg, DEFAULT_CONFIG)
        self.assertEqual(disk_cfg["trip"]["timezone"], "UTC")
        self.assertIsNone(disk_cfg["trip"]["default_days"])

        example_files = sorted((REPO_ROOT / "examples").glob("*.example.yml"))
        self.assertEqual(len(example_files), 7)
        for ex in example_files:
            parsed = load_yaml_file(ex)
            self.assertIsInstance(parsed, dict, f"Invalid YAML dict in {ex.name}")

        readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        cli_doc_text = (REPO_ROOT / "docs" / "cli-reference.md").read_text(encoding="utf-8")
        cfg_doc_text = (REPO_ROOT / "docs" / "configuration-and-schemas.md").read_text(encoding="utf-8")

        global_flags, cmd_specs = iter_cli_command_specs()
        self.assertEqual(len(cmd_specs), 18)
        for g_flag in global_flags:
            self.assertIn(f"`{g_flag}`", cli_doc_text)

        for spec in cmd_specs:
            self.assertIn(f"`cairn {spec.name}`", readme_text)
            self.assertIn(f"### `cairn {spec.name}`", cli_doc_text)
            for flag in spec.flags:
                self.assertIn(f"`{flag}`", cli_doc_text, f"Missing flag {flag} for cairn {spec.name}")
            for nested in spec.nested:
                self.assertIn(f"#### `cairn {nested.name}`", cli_doc_text)
                for n_flag in nested.flags:
                    self.assertIn(f"`{n_flag}`", cli_doc_text, f"Missing nested flag {n_flag} for {nested.name}")

        for sec_name in DEFAULT_CONFIG:
            self.assertIn(f"`{sec_name}`", cfg_doc_text)

        for src_file in sorted((REPO_ROOT / "src" / "cairn_log").rglob("*")):
            if src_file.is_file() and "__pycache__" not in src_file.parts:
                rel_posix = src_file.relative_to(REPO_ROOT).as_posix()
                self.assertIn(f"`{rel_posix}`", cfg_doc_text)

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
        """Verify config.yml -> shared/user.yml (or trip.lock.yml) -> trip.yml precedence and clean-cut require_trip."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.yml").write_text((REPO_ROOT / "config.yml").read_text(encoding="utf-8"), encoding="utf-8")
            (root / "shared").mkdir()
            (root / "trips").mkdir()

            # Clean cut (D1): require_trip=True raises ValueError when no trip workspace exists
            with self.assertRaises(ValueError):
                load_config(root / "config.yml", require_trip=True)

            # Global commands (require_trip=False) load without an active trip
            global_cfg = load_config(root / "config.yml", require_trip=False)
            self.assertIsNone(global_cfg.trip_root)
            self.assertEqual(global_cfg.trip.timezone, "UTC")

            # Tier 2: shared/user.yml overrides config.yml
            user_yml = root / "shared" / "user.yml"
            user_yml.write_text(
                "trip:\n  timezone: \"America/Denver\"\nmaps:\n  basemap: \"opentopo\"\n"
                "paths:\n  exiftool_path: \"/custom/workstation/exiftool\"\n",
                encoding="utf-8",
            )
            trip_dir = root / "trips" / "2026-09_ridge-walk"
            trip_dir.mkdir(parents=True)
            (trip_dir / "trip.yml").write_text(
                "maps:\n  basemap: \"usgs_topo\"\n",
                encoding="utf-8",
            )

            resolved = load_config(root / "config.yml", require_trip=True)
            self.assertEqual(resolved.trip_slug, "2026-09_ridge-walk")
            self.assertEqual(resolved.trip.timezone, "America/Denver")
            self.assertEqual(resolved.maps.basemap, "usgs_topo")

            # Save portable trip.lock.yml and verify host paths are stripped
            lock_path = save_trip_lock(resolved, "archive")
            self.assertTrue(lock_path.is_file())
            lock_text = lock_path.read_text(encoding="utf-8")
            self.assertNotIn("/custom/workstation/exiftool", lock_text)
            self.assertNotIn("credentials_path", lock_text)
            self.assertNotIn("shared_telemetry_db", lock_text)

            # Remove shared/user.yml (simulating standalone NAS archive on another machine)
            user_yml.unlink()
            from_lock = load_config(root / "config.yml", trip="2026-09_ridge-walk", require_trip=True)
            self.assertEqual(from_lock.trip.timezone, "America/Denver")
            self.assertEqual(from_lock.maps.basemap, "usgs_topo")


if __name__ == "__main__":
    unittest.main()
