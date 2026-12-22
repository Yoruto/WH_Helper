"""Architectural boundary tests enforcing View / Logic separation in src/workbench."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

_WORKBENCH_ROOT = Path(__file__).resolve().parents[2] / "src" / "workbench"


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    mods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mods.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module)
    return mods


class WorkbenchArchitectureBoundaryTests(unittest.TestCase):
    def test_view_state_and_pure_services_never_import_qt(self) -> None:
        pure_files = [
            _WORKBENCH_ROOT / "view_state.py",
            _WORKBENCH_ROOT / "reasons.py",
            _WORKBENCH_ROOT / "error_catalog.py",
            _WORKBENCH_ROOT / "services" / "models.py",
            _WORKBENCH_ROOT / "services" / "config_service.py",
            _WORKBENCH_ROOT / "services" / "params_schema.py",
            _WORKBENCH_ROOT / "services" / "account_service.py",
            _WORKBENCH_ROOT / "services" / "symbol_io.py",
            _WORKBENCH_ROOT / "services" / "main_contract_service.py",
            _WORKBENCH_ROOT / "services" / "dingtalk.py",
            _WORKBENCH_ROOT / "services" / "diagnostics_bundle.py",
        ]
        for path in pure_files:
            mods = _imported_modules(path)
            qt_mods = [m for m in mods if m.startswith("PySide6")]
            self.assertEqual(qt_mods, [], f"{path.name} must not import PySide6: {qt_mods}")

    def test_views_never_import_bridges_or_state_store_or_services(self) -> None:
        forbidden_prefixes = (
            "bridges",
            "contracts",
            "strategy_core.state",
            "workbench.services",
        )
        for path in (_WORKBENCH_ROOT / "views").glob("*.py"):
            mods = _imported_modules(path)
            bad = [m for m in mods if any(m == p or m.startswith(p + ".") for p in forbidden_prefixes)]
            self.assertEqual(bad, [], f"views/{path.name} must stay pure-rendering, found: {bad}")

    def test_app_never_imports_state_store_or_reconcile_directly(self) -> None:
        app_path = _WORKBENCH_ROOT / "app.py"
        tree = ast.parse(app_path.read_text(encoding="utf-8"))
        mods = _imported_modules(app_path)
        bad_mods = [m for m in mods if m == "strategy_core.state" or m.startswith("strategy_core.state.")]
        self.assertEqual(bad_mods, [], f"app.py must not import strategy_core.state directly: {bad_mods}")
        imported_names: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    imported_names.add(alias.name)
        for forbidden in ("StateStore", "reconcile_symbol_state"):
            self.assertNotIn(forbidden, imported_names, f"app.py must not import {forbidden} directly")


if __name__ == "__main__":
    unittest.main()
