"""Tests for M4 (V01-FIX-07): split config, app-root path anchoring, CTP worker/ASCII flow, and packaging hygiene."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bridges.wh6.bridge import WH6Bridge
from bridges.wh6.launcher import resolve_wh6_exe_path
from bridges.wh6.ui_tree import load_ui_map
from contracts import (
    APP_VERSION,
    app_root,
    default_config_path,
    load_app_config,
    resolve_app_path,
)
from strategy_core.market.ctp_adapter import create_ctp_market_client, resolve_ctp_python
from strategy_core.market.ctp_market import resolve_ctp_worker_command
from strategy_core.market.ctp_worker import _create_ascii_flow_dir
from workbench.factory import create_bridge
from workbench.services.config_service import WorkbenchConfigService

_REPO_ROOT = Path(__file__).resolve().parents[1]


class SplitConfigAndPathAnchoringTests(unittest.TestCase):
    def test_split_config_loads_and_saves_trade_and_symbols_independently(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "测试 空间" / "WH_Helper_v0.1.0"
            cfg_dir = root / "config"
            cfg_dir.mkdir(parents=True)
            for fname in ("runtime.json", "trade.json", "symbols.json", "symbols_night.json"):
                shutil.copy2(_REPO_ROOT / "config" / fname, cfg_dir / fname)
            # Normalize local exe_path in temp copy so developer machine settings do not skew test.
            rt_tmp = json.loads((cfg_dir / "runtime.json").read_text(encoding="utf-8"))
            rt_tmp.setdefault("bridges", {}).setdefault("wh6", {})["exe_path"] = ""
            (cfg_dir / "runtime.json").write_text(
                json.dumps(rt_tmp, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )

            orig_runtime = (cfg_dir / "runtime.json").read_text(encoding="utf-8")
            orig_trade = (cfg_dir / "trade.json").read_text(encoding="utf-8")
            orig_symbols = (cfg_dir / "symbols.json").read_text(encoding="utf-8")
            expected_day_count = len(json.loads(orig_symbols)["symbols"])
            expected_night_count = len(
                json.loads((cfg_dir / "symbols_night.json").read_text(encoding="utf-8"))["symbols"]
            )

            # Change CWD to an unrelated directory to prove zero CWD dependence
            other_cwd = Path(tmp) / "unrelated_cwd"
            other_cwd.mkdir()
            prev_cwd = os.getcwd()
            try:
                os.chdir(other_cwd)
                with patch.dict(os.environ, {"WH_HELPER_ROOT": str(root)}):
                    self.assertEqual(app_root(), root.resolve())
                    self.assertEqual(default_config_path(), (cfg_dir / "runtime.json").resolve())

                    svc = WorkbenchConfigService()
                    self.assertTrue(svc.loaded.is_split)
                    self.assertEqual(len(svc.symbols), expected_day_count)
                    self.assertEqual(svc.state_file_path(), (root / ".local" / "wh6-bridge" / "state.json").resolve())

                    # Saving trade settings mutates ONLY trade.json
                    svc.save_trade_settings(dict(svc.trade_settings, max_volume=12))
                    self.assertEqual((cfg_dir / "runtime.json").read_text(encoding="utf-8"), orig_runtime)
                    self.assertEqual((cfg_dir / "symbols.json").read_text(encoding="utf-8"), orig_symbols)
                    self.assertEqual(json.loads((cfg_dir / "trade.json").read_text(encoding="utf-8"))["max_volume"], 12)

                    # Duplicate add is rejected without mutating files
                    trade_after_save = (cfg_dir / "trade.json").read_text(encoding="utf-8")
                    dup_res = svc.add_symbol(
                        {
                            "name": "重复",
                            "contract_id": svc.symbols[0]["contract_id"],
                            "tick_size": "1",
                            "multiplier": "10",
                            "open_offset": "20",
                            "stop_offset": "10",
                            "profit_offset": "30",
                        },
                        engine_running=False,
                    )
                    self.assertFalse(dup_res.ok)

                    # Adding a new symbol mutates ONLY symbols.json
                    res = svc.add_symbol(
                        {
                            "name": "塑料",
                            "contract_id": "DCE.l2701",
                            "tick_size": "1",
                            "multiplier": "5",
                            "open_offset": "20",
                            "stop_offset": "10",
                            "profit_offset": "30",
                        },
                        engine_running=False,
                    )
                    self.assertTrue(res.ok)
                    self.assertEqual((cfg_dir / "runtime.json").read_text(encoding="utf-8"), orig_runtime)
                    self.assertEqual((cfg_dir / "trade.json").read_text(encoding="utf-8"), trade_after_save)
                    sym_doc = json.loads((cfg_dir / "symbols.json").read_text(encoding="utf-8"))
                    self.assertEqual(len(sym_doc["symbols"]), expected_day_count + 1)
                    self.assertNotEqual((cfg_dir / "symbols.json").read_text(encoding="utf-8"), orig_symbols)

                    # Switching to night symbols via override loads all night contracts cleanly
                    night_loaded = load_app_config(symbols_override="config/symbols_night.json")
                    self.assertEqual(len(night_loaded.config["symbols"]), expected_night_count)
                    self.assertEqual(night_loaded.config["trade"]["max_volume"], 12)

                    # Bridge factory anchors credentials_file to portable root (never CWD)
                    bridge = create_bridge("wh6", night_loaded.config, base_dir=night_loaded.base_dir)
                    self.assertIsInstance(bridge, WH6Bridge)
                    assert isinstance(bridge, WH6Bridge)
                    self.assertEqual(
                        Path(bridge.credentials_file),
                        (root / ".local" / "wh6_credentials.json").resolve(),
                    )
                    self.assertEqual(bridge.exe_path, "")
            finally:
                os.chdir(prev_cwd)

    def test_no_hardcoded_dev_paths_in_config_or_wh6_defaults(self) -> None:
        cfg_dir = _REPO_ROOT / "config"
        for fpath in cfg_dir.glob("*.json"):
            text = fpath.read_text(encoding="utf-8")
            self.assertNotIn("D:\\wh6", text)
            self.assertNotIn("E:\\online-trader", text)
            self.assertNotIn("E:\\WH_Helper", text)

        with (
            patch.dict(os.environ, {"WH6_EXE_PATH": ""}, clear=False),
            patch("bridges.wh6.launcher.psutil.process_iter", return_value=[]),
            patch("bridges.wh6.launcher.discover_wh6_exe_paths", return_value=[]),
        ):
            self.assertIsNone(resolve_wh6_exe_path(None, credentials_file=Path("nonexistent_creds.json")))

        # Credentials file exe_path fallback works cleanly when runtime.json leaves exe_path empty
        with tempfile.TemporaryDirectory() as tmp:
            cred = Path(tmp) / "wh6_credentials.json"
            cred.write_text(
                json.dumps({"wh6_account": "demo", "wh6_password": "pw", "exe_path": r"C:\WH6\mytrader_wh.exe"}),
                encoding="utf-8",
            )
            with (
                patch.dict(os.environ, {"WH6_EXE_PATH": ""}, clear=False),
                patch("bridges.wh6.launcher.psutil.process_iter", return_value=[]),
            ):
                resolved = resolve_wh6_exe_path("", credentials_file=cred)
            self.assertEqual(resolved, Path(r"C:\WH6\mytrader_wh.exe"))

    def test_ctp_worker_command_has_no_python_c_and_uses_frozen_submode(self) -> None:
        # Source mode: uses `-m strategy_core.market.ctp_worker`, never `-c`, never E:\online-trader
        client_src = create_ctp_market_client(
            "tcp://182.254.243.31:30011",
            broker_id="9999",
            python_executable=sys.executable,
        )
        cmd_src = client_src._command_override
        self.assertIsNotNone(cmd_src)
        assert cmd_src is not None
        self.assertNotIn("-c", cmd_src)
        self.assertEqual(cmd_src[-2:], ["-m", "strategy_core.market.ctp_worker"])
        self.assertNotIn("online-trader", " ".join(cmd_src).lower())

        # Frozen mode: spawns `[WH_Helper.exe, "--ctp-worker"]` with PYINSTALLER_RESET_ENVIRONMENT=1
        with (
            patch("strategy_core.market.ctp_adapter.is_frozen", return_value=True),
            patch.object(sys, "frozen", True, create=True),
            patch.object(sys, "executable", r"C:\测试 目录\WH_Helper_v0.1.0\WH_Helper.exe"),
        ):
            self.assertEqual(
                resolve_ctp_worker_command(),
                [str(Path(r"C:\测试 目录\WH_Helper_v0.1.0\WH_Helper.exe").resolve()), "--ctp-worker"],
            )
            client_frozen = create_ctp_market_client("tcp://182.254.243.31:30011", broker_id="9999")
            self.assertEqual(
                client_frozen._command_override,
                [str(Path(r"C:\测试 目录\WH_Helper_v0.1.0\WH_Helper.exe").resolve()), "--ctp-worker"],
            )
            assert client_frozen._env_override is not None
            self.assertEqual(client_frozen._env_override.get("PYINSTALLER_RESET_ENVIRONMENT"), "1")

        # Without openctp_ctp and without WH_CTP_PYTHON, raises actionable error (no E:\online-trader fallback)
        with (
            patch("strategy_core.market.ctp_adapter.is_frozen", return_value=False),
            patch("strategy_core.market.ctp_adapter.importlib.util.find_spec", return_value=None),
            patch.dict(os.environ, {"WH_CTP_PYTHON": ""}, clear=False),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                resolve_ctp_python()
            self.assertIn("openctp-ctp", str(ctx.exception))

    def test_ctp_ascii_flow_dir_handles_non_ascii_temp_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cjk_temp = Path(tmp) / "中文用户名_临时目录"
            cjk_temp.mkdir()
            actual_dir, ascii_path = _create_ascii_flow_dir(base_temp=cjk_temp)
            try:
                self.assertTrue(ascii_path.isascii(), f"Expected ASCII flow path, got: {ascii_path!r}")
                self.assertTrue(Path(ascii_path).exists())
            finally:
                shutil.rmtree(actual_dir, ignore_errors=True)

    def test_ui_map_resource_and_version_alignment(self) -> None:
        ui_map = load_ui_map()
        self.assertGreater(len(ui_map.nodes), 0)
        with self.assertRaises(FileNotFoundError) as ctx:
            load_ui_map(Path("Z:/nonexistent/wh6_ui_map.json"))
        self.assertIn("wh6_ui_map.json", str(ctx.exception))

        pyproject = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(pyproject["project"]["version"], APP_VERSION)
        self.assertEqual(APP_VERSION, "0.7.12")
        self.assertEqual(resolve_app_path("config/runtime.json"), (_REPO_ROOT / "config" / "runtime.json").resolve())

    def test_verify_runtime_output_file_and_none_stdout_fallback(self) -> None:
        import importlib.util

        entry_spec = importlib.util.spec_from_file_location("wh_entry", _REPO_ROOT / "release" / "entry.py")
        assert entry_spec is not None and entry_spec.loader is not None
        entry_mod = importlib.util.module_from_spec(entry_spec)
        entry_spec.loader.exec_module(entry_mod)

        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "report.json"
            with patch.object(sys, "stdout", None):
                entry_mod._emit_cli_json(
                    {"ok": True, "mode": "explicit"},
                    output_path=str(out_file),
                    default_filename="verify_runtime_report.json",
                )
            self.assertEqual(json.loads(out_file.read_text(encoding="utf-8"))["mode"], "explicit")

            with patch.dict(os.environ, {"WH_HELPER_ROOT": tmp}), patch.object(sys, "stdout", None):
                entry_mod._emit_cli_json(
                    {"ok": True, "mode": "fallback"}, output_path=None, default_filename="verify_runtime_report.json"
                )
            fallback_file = Path(tmp) / ".local" / "verify_runtime_report.json"
            self.assertTrue(fallback_file.is_file())
            self.assertEqual(json.loads(fallback_file.read_text(encoding="utf-8"))["mode"], "fallback")

    def test_auto_discover_wh6_exe_path_prioritizes_simulation_and_writes_local_cache(self) -> None:
        from bridges.wh6.launcher import discover_wh6_exe_paths

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sim_exe = root / "wh6模拟版" / "mytrader_wh.exe"
            sim_exe.parent.mkdir(parents=True)
            sim_exe.write_bytes(b"MZ")
            gen_exe = root / "wh6" / "mytrader_wh.exe"
            gen_exe.parent.mkdir(parents=True)
            gen_exe.write_bytes(b"MZ")

            with (
                patch("bridges.wh6.launcher._discover_wh6_from_registry", return_value=[(50, gen_exe), (100, sim_exe)]),
                patch("bridges.wh6.launcher._discover_wh6_from_shortcuts", return_value=[]),
                patch("bridges.wh6.launcher._discover_wh6_from_common_dirs", return_value=[]),
            ):
                found = discover_wh6_exe_paths()
            self.assertEqual(found[0], sim_exe)

            # Auto-init caches discovered exe_path in .local/wh6_local.json without mutating config/*.json
            cfg_dir = root / "app" / "config"
            cfg_dir.mkdir(parents=True)
            for fname in ("runtime.json", "trade.json", "symbols.json", "symbols_night.json"):
                shutil.copy2(_REPO_ROOT / "config" / fname, cfg_dir / fname)
            rt_tmp = json.loads((cfg_dir / "runtime.json").read_text(encoding="utf-8"))
            rt_tmp.setdefault("bridges", {}).setdefault("wh6", {})["exe_path"] = ""
            (cfg_dir / "runtime.json").write_text(
                json.dumps(rt_tmp, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            orig_rt = (cfg_dir / "runtime.json").read_text(encoding="utf-8")
            orig_trade = (cfg_dir / "trade.json").read_text(encoding="utf-8")
            orig_symbols = (cfg_dir / "symbols.json").read_text(encoding="utf-8")

            svc = WorkbenchConfigService(cfg_dir / "runtime.json")
            with patch("bridges.wh6.launcher.discover_wh6_exe_paths", return_value=[sim_exe]):
                chosen = svc.auto_configure_wh6_exe_path()
            self.assertEqual(chosen, sim_exe)
            local_cache = root / "app" / ".local" / "wh6_local.json"
            self.assertTrue(local_cache.is_file())
            self.assertEqual(json.loads(local_cache.read_text(encoding="utf-8"))["exe_path"], str(sim_exe))
            self.assertEqual((cfg_dir / "runtime.json").read_text(encoding="utf-8"), orig_rt)
            self.assertEqual((cfg_dir / "trade.json").read_text(encoding="utf-8"), orig_trade)
            self.assertEqual((cfg_dir / "symbols.json").read_text(encoding="utf-8"), orig_symbols)

            # Subsequent startup reads cached path from .local/wh6_local.json without rediscovery
            with patch("bridges.wh6.launcher.discover_wh6_exe_paths", side_effect=AssertionError("should use cache")):
                self.assertEqual(svc.auto_configure_wh6_exe_path(), sim_exe)

            # create_bridge picks up cached exe_path when runtime.json leaves exe_path empty
            bridge = create_bridge("wh6", svc.config, base_dir=svc.base_dir)
            self.assertIsInstance(bridge, WH6Bridge)
            assert isinstance(bridge, WH6Bridge)
            self.assertEqual(bridge.exe_path, str(sim_exe))


if __name__ == "__main__":
    unittest.main()
