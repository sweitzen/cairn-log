"""
cairn-log :: Architecture, Docstring & Static Hygiene Tests
===========================================================

Enforces repository-wide structural invariants via AST inspection:
  - Every Python module, class, and non-dunder function/method has a docstring.
  - Production code under ``src/cairn_log/`` contains zero ``assert`` statements
    and zero unused top-level imports.
  - Strict one-way layer discipline: ``adapters/`` never imports ``config``,
    ``sqlite3``, or ``pipeline/``; ``core/`` never imports ``pipeline/`` or
    ``terrain/``; ``terrain/`` never imports ``pipeline/``; and ``pipeline/``
    stages avoid sideways imports.
"""

from __future__ import annotations

import ast
import tempfile
import unittest
from pathlib import Path

from tests._helpers import REPO_ROOT, SRC_DIR


class TestArchitecture(unittest.TestCase):
    """Static AST checks for docstrings, hygiene, and package layer isolation."""

    def test_ast_docstrings_hygiene_and_layer_discipline(self) -> None:
        """Verify docstrings, zero production asserts, zero unused imports, and strict layer boundaries."""
        py_files = sorted(
            [REPO_ROOT / "cairn.py"]
            + list(SRC_DIR.rglob("*.py"))
            + list((REPO_ROOT / "tests").rglob("*.py"))
        )
        self.assertGreaterEqual(len(py_files), 35)

        for pyf in py_files:
            rel = pyf.relative_to(REPO_ROOT).as_posix()
            is_prod = rel.startswith("src/cairn_log/") or rel == "cairn.py"
            source = pyf.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=rel)

            self.assertIsNotNone(ast.get_docstring(tree), f"Missing module docstring in {rel}")

            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef):
                    self.assertIsNotNone(
                        ast.get_docstring(node),
                        f"Missing docstring on class {node.name} in {rel}:L{node.lineno}",
                    )
                elif isinstance(node, ast.FunctionDef):
                    if not (node.name.startswith("__") and node.name.endswith("__")):
                        self.assertIsNotNone(
                            ast.get_docstring(node),
                            f"Missing docstring on def {node.name}() in {rel}:L{node.lineno}",
                        )
                elif is_prod and isinstance(node, ast.Assert):
                    self.fail(f"Production assert statement found in {rel}:L{node.lineno}")

            if is_prod:
                all_names: set[str] = set()
                for node in tree.body:
                    if isinstance(node, ast.Assign):
                        for tgt in node.targets:
                            if isinstance(tgt, ast.Name) and tgt.id == "__all__" and isinstance(node.value, (ast.List, ast.Tuple)):
                                for elt in node.value.elts:
                                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                                        all_names.add(elt.value)
                imports: list[tuple[int, str]] = []
                for node in tree.body:
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            imports.append((node.lineno, alias.asname or alias.name.split(".")[0]))
                    elif isinstance(node, ast.ImportFrom) and node.module != "__future__":
                        for alias in node.names:
                            if alias.name != "*":
                                imports.append((node.lineno, alias.asname or alias.name))
                used = set(all_names)
                for node in ast.walk(tree):
                    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                        used.add(node.id)
                unused = [f"{nm} (L{ln})" for ln, nm in imports if nm not in used]
                self.assertEqual(unused, [], f"Unused top-level import(s) in {rel}: {unused}")

            imported_mods: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module:
                    imported_mods.add(node.module)
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        imported_mods.add(alias.name)

            if rel.startswith("src/cairn_log/adapters/"):
                for mod in imported_mods:
                    self.assertFalse(mod.startswith("cairn_log.pipeline"), f"{rel} must not import {mod}")
                    self.assertFalse(mod.startswith("cairn_log.config"), f"{rel} must not import {mod}")
                    self.assertFalse(mod == "sqlite3", f"{rel} must not import sqlite3")

            if rel.startswith("src/cairn_log/core/"):
                for mod in imported_mods:
                    self.assertFalse(mod.startswith("cairn_log.pipeline"), f"{rel} must not import {mod}")
                    self.assertFalse(mod.startswith("cairn_log.terrain"), f"{rel} must not import {mod}")

            if rel.startswith("src/cairn_log/terrain/"):
                for mod in imported_mods:
                    self.assertFalse(mod.startswith("cairn_log.pipeline"), f"{rel} must not import {mod}")

            if rel.startswith("src/cairn_log/pipeline/") and pyf.name not in ("maps.py", "workspace.py"):
                for mod in imported_mods:
                    if mod.startswith("cairn_log.pipeline."):
                        self.fail(f"Disallowed sideways pipeline import {mod} in {rel}")

            # Zero unused non-underscored function parameters in production modules
            if is_prod:
                for node in ast.walk(tree):
                    if isinstance(node, ast.FunctionDef) and not (node.name.startswith("__") and node.name.endswith("__")):
                        arg_names = [
                            a.arg for a in (node.args.posonlyargs + node.args.args + node.args.kwonlyargs)
                            if a.arg not in ("self", "cls") and not a.arg.startswith("_")
                        ]
                        used_names = {
                            sub.id for sub in ast.walk(node)
                            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load)
                        }
                        unused_args = [a for a in arg_names if a not in used_names]
                        self.assertEqual(
                            unused_args,
                            [],
                            f"Unused parameter(s) in {rel}:L{node.lineno} {node.name}(): {unused_args}",
                        )

            # Zero cross-object private attribute accesses (._foo) across src/ and tests/
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute) and node.attr.startswith("_") and not node.attr.startswith("__"):
                    if not (isinstance(node.value, ast.Name) and node.value.id in ("self", "cls", "parser", "subp")):
                        self.fail(f"Cross-object private attribute access '.{node.attr}' in {rel}:L{node.lineno}")

    def test_config_cli_and_readme_zero_drift(self) -> None:
        """Verify config.yml, DEFAULT_CONFIG, CLI subcommands, and README.md stay 100% synchronized."""
        from cairn_log.cli import build_parser
        from cairn_log.config import DEFAULT_CONFIG
        from cairn_log.core.yaml_io import load_yaml_file

        cfg_yml = load_yaml_file(REPO_ROOT / "config.yml")
        self.assertIsInstance(cfg_yml, dict)

        def _walk(d: dict, prefix: str = "") -> dict[str, object]:
            """Flatten nested config dicts into dotted leaf keys."""
            out: dict[str, object] = {}
            for k, v in d.items():
                full = f"{prefix}.{k}" if prefix else str(k)
                if isinstance(v, dict) and v:
                    out.update(_walk(v, full))
                else:
                    out[full] = v
            return out

        flat_def = _walk(DEFAULT_CONFIG)
        flat_yml = _walk(cfg_yml)
        self.assertEqual(set(flat_def.keys()), set(flat_yml.keys()))
        for k in sorted(flat_def.keys()):
            self.assertEqual(flat_def[k], flat_yml[k], f"Default value drift on config key {k!r}")

        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        n_sections = len(DEFAULT_CONFIG)
        self.assertIn(f"into {n_sections} typed sections", readme)
        for sec_name in DEFAULT_CONFIG:
            self.assertIn(f"| **`{sec_name}`** |", readme, f"Config section {sec_name!r} missing from README table")

        parser = build_parser()
        sub_act = next(a for a in parser._actions if hasattr(a, "choices") and isinstance(a.choices, dict))
        for cmd in sub_act.choices:
            self.assertIn(f"| **`{cmd}`** |", readme, f"CLI subcommand {cmd!r} missing from README Command Reference")

        for core_mod in sorted((SRC_DIR / "cairn_log" / "core").glob("*.py")):
            if core_mod.name != "__init__.py":
                self.assertIn(core_mod.name, readme, f"Core module {core_mod.name} missing from README architecture tree")

    def test_pretty_route_title_and_photo_sources_bugfix(self) -> None:
        """Verify unified pretty_route_title strips photo- prefix and photo_sources error message fix."""
        from cairn_log.core.gpx_io import pretty_route_title
        from cairn_log.core.photo_sources import resolve_photo_sources

        self.assertEqual(
            pretty_route_title("photo-20261121-chiricahua-national-park.gpx"),
            "Chiricahua National Park",
        )
        self.assertEqual(
            pretty_route_title("onx-20261122-hermit-rest-th-to-santa-maria-spring.gpx"),
            "Hermit Rest TH to Santa Maria Spring",
        )

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            s_yml = t / "sources.yml"
            s_yml.write_text("directories:\n  - /nonexistent/cairn_missing_dir\n", encoding="utf-8")
            with self.assertRaises(FileNotFoundError) as ctx:
                resolve_photo_sources(s_yml)
            msg = str(ctx.exception)
            self.assertIn("Missing or offline directories", msg)
            self.assertNotIn("Paths that are files instead of directories", msg)


if __name__ == "__main__":
    unittest.main()
