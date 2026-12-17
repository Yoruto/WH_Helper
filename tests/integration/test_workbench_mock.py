"""Integration tests for StrategyWorkbench and CLI factory with MockBridge."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from bridges.mock import MockBridge
from workbench import create_bridge, extract_wh6_contract_map


class WorkbenchIntegrationTests(unittest.TestCase):
    def test_config_and_bridge_factory(self) -> None:
        cfg_path = Path(__file__).resolve().parents[2] / "config" / "symbols_sim.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))

        mapping = extract_wh6_contract_map(cfg)
        self.assertEqual(mapping["CFFEX.IF2701"], "IF2701")
        self.assertEqual(mapping["DCE.y2701"], "y2701")
        self.assertEqual(mapping["SHFE.ru2701"], "ru2701")

        mock_bridge = create_bridge("mock", cfg, dry_run=True)
        self.assertIsInstance(mock_bridge, MockBridge)

    def test_workbench_renders_mock_bridge_offscreen(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6.QtWidgets import QApplication
            from workbench import StrategyWorkbench
        except ImportError:
            self.skipTest("PySide6 is not installed")
            return

        app = QApplication.instance() or QApplication([])
        bridge = MockBridge(auto_fill=True)
        bridge.seed_position("CFFEX.IF2701", "LONG", today_qty=2, avg_price="3980.0")

        cfg_path = Path(__file__).resolve().parents[2] / "config" / "symbols_sim.json"
        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_cfg = Path(tmpdir) / "symbols_sim.json"
            tmp_cfg.write_text(cfg_path.read_text(encoding="utf-8"), encoding="utf-8")
            win = StrategyWorkbench(
                config_path=tmp_cfg,
                bridge=bridge,
                auto_refresh_ms=0,
            )
            try:
                launch_res = win.launch_terminal()
                self.assertIsNotNone(launch_res)
                assert launch_res is not None
                self.assertTrue(launch_res.connected)
                self.assertEqual(win.sym_table.rowCount(), 6)
                self.assertEqual(win.pos_table.rowCount(), 1)
                self.assertEqual(win.pos_table.item(0, 0).text(), "CFFEX.IF2701")
                self.assertEqual(win.pos_table.item(0, 2).text(), "2")

                # Add 4 contracts (黄金, 棕榈油, 橡胶, 塑料) and sync watchlist
                for name, cid in [
                    ("黄金", "SHFE.au2702"),
                    ("棕榈油", "DCE.p2701"),
                    ("橡胶", "SHFE.ru2701"),
                    ("塑料", "DCE.l2701"),
                ]:
                    win.add_symbol(
                        {
                            "name": name,
                            "contract_id": cid,
                            "tick_size": "1",
                            "multiplier": "10",
                            "open_offset": "20",
                            "stop_offset": "10",
                            "profit_offset": "30",
                            "order_volume": 1,
                        }
                    )
                # SHFE.ru2701 is already in symbols_sim.json, so 3 new added -> total 9
                self.assertEqual(win.sym_table.rowCount(), 9)
                sync_res = win.sync_watchlist_to_bridge()
                self.assertIsNotNone(sync_res)
                assert sync_res is not None
                self.assertTrue(sync_res.ok)
                self.assertEqual(len(bridge.get_watchlist()), 9)
                self.assertIn("SHFE.au2702", bridge.get_watchlist())
                self.assertIn("DCE.p2701", bridge.get_watchlist())
                self.assertIn("DCE.l2701", bridge.get_watchlist())

                # Verify config persisted to disk (reload from tmp_cfg)
                reloaded = json.loads(tmp_cfg.read_text(encoding="utf-8"))
                reloaded_ids = [s["contract_id"] for s in reloaded["symbols"]]
                self.assertIn("SHFE.au2702", reloaded_ids)
                self.assertEqual(len(reloaded_ids), 9)

                # Removing a contract with open position soft-disables instead of deleting
                self.assertFalse(win.remove_symbol("CFFEX.IF2701"))
                if_spec = next(s for s in win.config["symbols"] if s["contract_id"] == "CFFEX.IF2701")
                self.assertFalse(if_spec["enabled"])

                # Removing a flat contract physically deletes and persists
                self.assertTrue(win.remove_symbol("DCE.l2701"))
                reloaded2 = json.loads(tmp_cfg.read_text(encoding="utf-8"))
                self.assertNotIn("DCE.l2701", [s["contract_id"] for s in reloaded2["symbols"]])

                # Engine running locks symbol mutations
                class _FakeRunningWorker:
                    def isRunning(self) -> bool:
                        return True

                win._worker = _FakeRunningWorker()  # type: ignore[assignment]
                self.assertFalse(
                    win.add_symbol(
                        {
                            "name": "白银",
                            "contract_id": "SHFE.ag2702",
                            "tick_size": "1",
                            "multiplier": "15",
                            "open_offset": "20",
                            "stop_offset": "10",
                            "profit_offset": "30",
                        }
                    )
                )
                self.assertIsNone(win.toggle_symbol_enabled("SHFE.au2702"))
                self.assertFalse(win.remove_symbol("SHFE.au2702"))
                win._worker = None
            finally:
                win.close()
                app.processEvents()

    def test_strategy_exposure_and_parameter_editing_offscreen(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6.QtWidgets import QApplication
            from workbench import StrategyWorkbench
        except ImportError:
            self.skipTest("PySide6 is not installed")
            return

        app = QApplication.instance() or QApplication([])
        bridge = MockBridge(auto_fill=True)
        cfg_path = Path(__file__).resolve().parents[2] / "config" / "symbols_sim.json"
        import tempfile

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_cfg = Path(tmpdir) / "symbols_sim.json"
            tmp_cfg.write_text(cfg_path.read_text(encoding="utf-8"), encoding="utf-8")
            win = StrategyWorkbench(
                config_path=tmp_cfg,
                bridge=bridge,
                auto_refresh_ms=0,
            )
            try:
                win.show()
                app.processEvents()
                # Navigation sections match OnlineTrader-style workbench
                self.assertEqual(win.nav_tabs.count(), 4)
                self.assertEqual(win.cfg_sym_table.rowCount(), 6)
                self.assertEqual(win.session_table.rowCount(), 6)

                # Edit trade parameter via exposed StrategyParametersPanel and save
                win._show_section(2, 1)
                app.processEvents()
                panel = win.strategy_params_panel
                panel.parameter_fields["max_volume"].setText("12")
                panel.parameter_switches["half_close_enabled"].setChecked(True)
                self.assertIn("已修改", panel.dirty_label.text())
                panel.save_button.click()
                self.assertEqual(win.config["trade"]["max_volume"], 12)
                self.assertTrue(win.config["trade"]["half_close_enabled"])
                reloaded = json.loads(tmp_cfg.read_text(encoding="utf-8"))
                self.assertEqual(reloaded["trade"]["max_volume"], 12)
                self.assertTrue(reloaded["trade"]["half_close_enabled"])

                # Invalid input blocks save and highlights field
                panel.parameter_fields["risk_per_trade_ratio"].setText("1.5")
                panel.save_button.click()
                self.assertFalse(panel.feedback_label.isHidden())
                self.assertIn("比例值", panel.feedback_label.text())
                self.assertEqual(win.config["trade"]["risk_per_trade_ratio"], "0.002")

                # Edit symbol offsets and verify persistence
                orig_spec = dict(win.config["symbols"][0])
                orig_spec["open_offset"] = "45.0"
                self.assertTrue(win.edit_symbol("CFFEX.IF2701", orig_spec))
                reloaded2 = json.loads(tmp_cfg.read_text(encoding="utf-8"))
                self.assertEqual(reloaded2["symbols"][0]["open_offset"], "45.0")

                # Feed a simulated tick event and verify strategy explanation card + table update
                win._show_section(0, 0)
                win.sym_table.selectRow(0)
                win._on_tick_events(
                    [
                        {
                            "contract_id": "CFFEX.IF2701",
                            "last": "4010.0",
                            "bid1": "4009.8",
                            "ask1": "4010.2",
                            "day_high": "4020.0",
                            "day_low": "3970.0",
                            "trigger_prices": {"LONG": "4015.0", "SHORT": "3975.0"},
                            "geometry_limit": "88.4",
                            "amplitude": "50.0",
                            "bars": [(29955000, "4000", "4012", "3998", "4010")],
                            "outcome": {"decision": {"reason": "TRIGGER_NOT_REACHED"}},
                            "exec_result": None,
                            "strategy_state": {
                                "position": None,
                                "day_stop": False,
                                "day_stop_reason": None,
                                "net_loss": "0",
                                "stop_streak": 0,
                                "target_count": 0,
                                "daily_orders_count": 1,
                                "pending_order": None,
                            },
                        }
                    ]
                )
                app.processEvents()
                self.assertEqual(win.sym_table.item(0, 1).text(), "4010")
                self.assertIn("4015", win.decision_fields["多头触发"].text())
                self.assertIn("3975", win.decision_fields["空头触发"].text())
                self.assertIn("价格尚未到达多/空触发线", win.decision_reason.text())
                self.assertEqual(win.candles_widget._code, "CFFEX.IF2701")
            finally:
                win.close()
                app.processEvents()

    def test_state_store_loads_utf8_bom(self) -> None:
        import tempfile
        from strategy_core.state import StateStore

        with tempfile.TemporaryDirectory() as tmpdir:
            state_file = Path(tmpdir) / "state_bom.json"
            # Simulate Windows PowerShell Set-Content -Encoding UTF8 (writes UTF-8 BOM)
            state_file.write_bytes(b"\xef\xbb\xbf{}\r\n")
            self.assertEqual(StateStore(state_file).load(), {})

            payload = {"CFFEX.IF2701": {"day_stop": True, "daily_orders_count": 2}}
            state_file.write_text(json.dumps(payload), encoding="utf-8-sig")
            loaded = StateStore(state_file).load()
            self.assertIn("CFFEX.IF2701", loaded)
            self.assertTrue(loaded["CFFEX.IF2701"]["day_stop"])
            self.assertEqual(loaded["CFFEX.IF2701"]["daily_orders_count"], 2)
            self.assertEqual(loaded["CFFEX.IF2701"]["fills"], [])

    def test_engine_worker_init_failure_recovers_ui_state(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6.QtWidgets import QApplication
            from workbench import StrategyWorkbench
        except ImportError:
            self.skipTest("PySide6 is not installed")
            return

        import tempfile

        app = QApplication.instance() or QApplication([])
        bridge = MockBridge(auto_fill=True)
        cfg_path = Path(__file__).resolve().parents[2] / "config" / "symbols_sim.json"

        with tempfile.TemporaryDirectory() as tmpdir:
            bad_state = Path(tmpdir) / "corrupt_state.json"
            bad_state.write_text("{not-valid-json", encoding="utf-8")

            tmp_cfg = Path(tmpdir) / "symbols_sim.json"
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["state_file"] = str(bad_state)
            tmp_cfg.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

            win = StrategyWorkbench(config_path=tmp_cfg, bridge=bridge)
            try:
                win.start_engine()
                self.assertIsNotNone(win._worker)
                self.assertTrue(win._worker.wait(5000))
                app.processEvents()
                # UI must recover from init crash rather than staying stuck in fake-running state
                self.assertTrue(win.start_btn.isEnabled())
                self.assertFalse(win.stop_btn.isEnabled())
                self.assertIn("[ERROR] 引擎异常退出:", win.log_view.toPlainText())
            finally:
                win.close()
                app.processEvents()


if __name__ == "__main__":
    unittest.main()
