"""Unit tests for the unpack-and-use green package builder and pythonw IPC compatibility."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _REPO_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from strategy_core.market.ctp_adapter import _prefer_console_python as adapter_prefer_console_python
from strategy_core.market.ctp_adapter import resolve_ctp_python
from strategy_core.market.ctp_market import _prefer_console_python as market_prefer_console_python
from strategy_core.market.ctp_market import resolve_ctp_worker_command


def _load_build_green():
    spec = importlib.util.spec_from_file_location("wh_build_green", _REPO_ROOT / "release" / "build_green.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_minimal_green_tree(root: Path, *, include_credentials: bool, embed_version: str = "3.12.10") -> None:
    bg = _load_build_green()
    major, minor = bg._embed_major_minor(embed_version)
    (root / "runtime").mkdir(parents=True, exist_ok=True)
    (root / "runtime" / "python.exe").write_bytes(b"MZ")
    (root / "runtime" / "pythonw.exe").write_bytes(b"MZ")
    (root / "runtime" / bg.GREEN_LAUNCH_SCRIPT_NAME).write_text(bg._render_green_launch_py(), encoding="utf-8")
    (root / "runtime" / f"python{major}{minor}._pth").write_text(
        bg._render_pth_content(major, minor),
        encoding="utf-8",
    )
    (root / "src" / "bridges" / "wh6" / "ui_tree").mkdir(parents=True, exist_ok=True)
    (root / "src" / "bridges" / "wh6" / "ui_tree" / "wh6_ui_map.json").write_text("{}", encoding="utf-8")
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    (root / "scripts" / "run_wh6_workbench.py").write_text("# stub\n", encoding="utf-8")
    (root / "config").mkdir(parents=True, exist_ok=True)
    for fname in bg.build_portable.ALLOWED_CONFIG_FILES:
        (root / "config" / fname).write_text('{"exe_path": ""}\n', encoding="utf-8")
    (root / bg.LAUNCHER_NAME).write_bytes(b"MZ_STUB")
    (root / "build_info.json").write_text('{"version": "0.3.0"}\n', encoding="utf-8")
    if include_credentials:
        (root / ".local").mkdir(parents=True, exist_ok=True)
        (root / ".local" / "wh6_credentials.json").write_text(
            json.dumps({"wh6_account": "sim_demo", "wh6_password": "secret"}),
            encoding="utf-8",
        )


class PythonwWorkerPreferenceTests(unittest.TestCase):
    def test_prefers_sibling_python_exe_when_present(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rt = Path(tmp) / "runtime"
            rt.mkdir()
            py_exe = rt / "python.exe"
            pyw_exe = rt / "pythonw.exe"
            py_exe.write_bytes(b"MZ")
            pyw_exe.write_bytes(b"MZ")

            self.assertEqual(Path(adapter_prefer_console_python(str(pyw_exe))), py_exe)
            self.assertEqual(Path(market_prefer_console_python(str(pyw_exe))), py_exe)
            self.assertEqual(Path(adapter_prefer_console_python(str(py_exe))), py_exe)

            with (
                patch("strategy_core.market.ctp_adapter.is_frozen", return_value=False),
                patch("strategy_core.market.ctp_adapter.importlib.util.find_spec", return_value=object()),
                patch.dict("os.environ", {"WH_CTP_PYTHON": ""}, clear=False),
                patch.object(sys, "executable", str(pyw_exe)),
            ):
                self.assertEqual(Path(resolve_ctp_python()), py_exe)

            with (
                patch.object(sys, "frozen", False, create=True),
                patch.object(sys, "executable", str(pyw_exe)),
            ):
                cmd = resolve_ctp_worker_command()
                self.assertEqual(Path(cmd[0]), py_exe)
                self.assertEqual(cmd[1:], ["-X", "utf8", "-m", "strategy_core.market.ctp_worker"])

    def test_keeps_pythonw_when_no_sibling_exists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pyw_only = Path(tmp) / "pythonw.exe"
            pyw_only.write_bytes(b"MZ")
            self.assertEqual(Path(adapter_prefer_console_python(str(pyw_only))), pyw_only)
            self.assertEqual(Path(market_prefer_console_python(str(pyw_only))), pyw_only)


class GreenPackagingTests(unittest.TestCase):
    def test_render_pth_and_native_exe_launcher_and_launch_guard(self) -> None:
        bg = _load_build_green()
        pth = bg._render_pth_content(3, 12)
        self.assertIn("../src", pth.splitlines())
        self.assertIn("Lib/site-packages", pth.splitlines())
        self.assertIn("import site", pth.splitlines())

        self.assertEqual(bg.LAUNCHER_NAME, "WH_Helper.exe")
        self.assertIn("启动WH_Helper.bat", bg.FORBIDDEN_DOC_AND_HELPER_NAMES)
        cs_src = bg._render_launcher_cs()
        self.assertIn("runtime", cs_src)
        self.assertIn("pythonw.exe", cs_src)
        self.assertIn("launch_green.py", cs_src)
        self.assertIn("WH_HELPER_ROOT", cs_src)
        with tempfile.TemporaryDirectory() as tmp:
            exe_path = Path(tmp) / "WH_Helper.exe"
            bg._build_launcher_exe(exe_path)
            self.assertTrue(exe_path.is_file())
            self.assertEqual(exe_path.read_bytes()[:2], b"MZ")
            self.assertLess(exe_path.stat().st_size, 64 * 1024)

        guard_src = bg._render_green_launch_py()
        compile(guard_src, "launch_green.py", "exec")
        ns: dict[str, object] = {}
        exec(compile(guard_src, "launch_green.py", "exec"), ns)
        is_temp_fn = ns["_is_inside_archive_temp_dir"]
        assert callable(is_temp_fn)

        with tempfile.TemporaryDirectory() as tmp:
            fake_temp = Path(tmp) / "Temp"
            fake_temp.mkdir()
            with (
                patch("tempfile.gettempdir", return_value=str(fake_temp)),
                patch.dict("os.environ", {"TEMP": str(fake_temp), "TMP": str(fake_temp)}, clear=False),
            ):
                self.assertTrue(is_temp_fn(fake_temp / "Rar$DIa1234.5678" / "WH_Helper_v0.3.0"))
                self.assertTrue(is_temp_fn(fake_temp / "7zO12345678" / "WH_Helper_v0.3.0"))
                self.assertTrue(is_temp_fn(fake_temp / "Temp1_WH_Helper.zip" / "WH_Helper_v0.3.0"))
                self.assertFalse(is_temp_fn(fake_temp / "normal_extract" / "WH_Helper_v0.3.0"))
                self.assertFalse(is_temp_fn(Path(tmp) / "WH_Helper_v0.3.0"))

    def test_validate_release_credentials_rejects_bad_inputs_without_leaking_secrets(self) -> None:
        bg = _load_build_green()
        secret_val = "TOP_SECRET_SIM_PASSWORD_998877"
        with tempfile.TemporaryDirectory() as tmp:
            cred = Path(tmp) / "wh6_credentials_release.json"
            with self.assertRaises(FileNotFoundError):
                bg._validate_release_credentials(cred)

            cred.write_text(json.dumps({"wh6_account": "demo_acc"}), encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                bg._validate_release_credentials(cred)
            self.assertIn("wh6_password", str(ctx.exception))

            cred.write_text(
                json.dumps({"wh6_account": "demo_acc", "wh6_password": secret_val, "mode": "live"}),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError) as ctx:
                bg._validate_release_credentials(cred)
            self.assertNotIn(secret_val, str(ctx.exception))

            cred.write_text(
                json.dumps(
                    {
                        "wh6_account": "demo_acc",
                        "wh6_password": secret_val,
                        "exe_path": r"D:\wh6模拟版\mytrader_wh.exe",
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError) as ctx:
                bg._validate_release_credentials(cred)
            self.assertNotIn(secret_val, str(ctx.exception))

            cred.write_text(json.dumps({"wh6_account": "demo_acc", "wh6_password": secret_val}), encoding="utf-8")
            bg._validate_release_credentials(cred)

    def test_audit_green_tree_enforces_structure_and_privacy_boundaries(self) -> None:
        bg = _load_build_green()
        with tempfile.TemporaryDirectory() as tmp:
            pkg_cred = Path(tmp) / "with_cred" / "WH_Helper_v0.3.0"
            _make_minimal_green_tree(pkg_cred, include_credentials=True)
            bg._audit_green_tree(pkg_cred, include_credentials=True)

            # Reject forbidden top-level docs/helpers/exe
            for bad_name in bg.FORBIDDEN_DOC_AND_HELPER_NAMES:
                bad_file = pkg_cred / bad_name
                bad_file.write_text("x", encoding="utf-8")
                with self.assertRaises(RuntimeError):
                    bg._audit_green_tree(pkg_cred, include_credentials=True)
                bad_file.unlink()

            # Reject extra files inside .local/
            extra = pkg_cred / ".local" / "state.json"
            extra.write_text("{}", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                bg._audit_green_tree(pkg_cred, include_credentials=True)
            extra.unlink()

            # Reject __pycache__ under src/
            cache_dir = pkg_cred / "src" / "__pycache__"
            cache_dir.mkdir()
            with self.assertRaises(RuntimeError):
                bg._audit_green_tree(pkg_cred, include_credentials=True)
            cache_dir.rmdir()

            # Reject hardcoded dev path in config/runtime.json
            rt = pkg_cred / "config" / "runtime.json"
            rt.write_text(json.dumps({"exe_path": r"D:\wh6模拟版\mytrader_wh.exe"}), encoding="utf-8")
            with self.assertRaises(RuntimeError):
                bg._audit_green_tree(pkg_cred, include_credentials=True)
            rt.write_text('{"exe_path": ""}\n', encoding="utf-8")

            # Reject missing import site in ._pth
            pth = pkg_cred / "runtime" / "python312._pth"
            orig_pth = pth.read_text(encoding="utf-8")
            pth.write_text("python312.zip\n.\n../src\n", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                bg._audit_green_tree(pkg_cred, include_credentials=True)
            pth.write_text(orig_pth, encoding="utf-8")

            # Sanitized mode forbids .local/ entirely
            pkg_clean = Path(tmp) / "clean" / "WH_Helper_v0.3.0"
            _make_minimal_green_tree(pkg_clean, include_credentials=False)
            bg._audit_green_tree(pkg_clean, include_credentials=False)
            (pkg_clean / ".local").mkdir()
            with self.assertRaises(RuntimeError):
                bg._audit_green_tree(pkg_clean, include_credentials=False)

    def test_validate_version_alignment_detects_mismatch(self) -> None:
        bg = _load_build_green()
        bg._validate_version_alignment(f"v{bg.APP_VERSION}")
        with self.assertRaises(RuntimeError):
            bg._validate_version_alignment("v9.9.9")

    def test_green_launch_py_forwards_sys_argv_to_managed_bootstrap(self) -> None:
        from unittest.mock import patch

        bg = _load_build_green()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime = root / "runtime"
            runtime.mkdir()
            (root / "versions").mkdir()
            (root / "active.json").write_text(json.dumps({"version": bg.APP_VERSION}), encoding="utf-8")
            captured: list[tuple[Path, list[str] | None]] = []
            boot = runtime / "bootstrap_updater.py"
            boot.write_text(
                "def launch_managed(root, argv=None):\n    return 0\n",
                encoding="utf-8",
            )
            launch_py = runtime / "launch_green.py"
            launch_py.write_text(bg._render_green_launch_py(), encoding="utf-8")
            spec = importlib.util.spec_from_file_location("test_launch_green_mod", launch_py)
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)

            def _capture_boot(app_dir: Path, argv: list[str] | None = None) -> int:
                captured.append((app_dir, argv))
                return 0

            with (
                patch.object(mod.sys, "argv", [str(launch_py), "--auto-start", "--bridge", "wh6"]),
                patch.object(mod.importlib.util, "module_from_spec") as mock_mfs,
                patch.object(mod.os, "chdir"),
            ):
                fake_boot = type("FakeBoot", (), {"launch_managed": staticmethod(_capture_boot)})()
                fake_loader = type("FakeLoader", (), {"exec_module": lambda _self, _m: None})()
                fake_spec = type("FakeSpec", (), {"loader": fake_loader})()
                mock_mfs.return_value = fake_boot
                with patch.object(mod.importlib.util, "spec_from_file_location", return_value=fake_spec):
                    self.assertEqual(mod.main(), 0)
            self.assertEqual(captured, [(root.resolve(), ["--auto-start", "--bridge", "wh6"])])


if __name__ == "__main__":
    unittest.main()
