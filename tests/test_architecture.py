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
