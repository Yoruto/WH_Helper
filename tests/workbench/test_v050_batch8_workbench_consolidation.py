"""Regression tests for v0.5.0 Batch 8 (S02 §3 workbench implementation consolidation)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from bridges.mock import MockBridge
from contracts import AccountConnectionState, BridgeError, BridgeStatus
from strategy_core.runtime import default_symbol_spec, default_trade_settings

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _make_two_symbol_config() -> dict:
    s1 = default_symbol_spec() | {
        "contract_id": "SHFE.au2702",
        "wh6_code": "au2702",
        "name": "沪金",
        "enabled": True,
        "open_offset": "10",
        "stop_offset": "5",
        "profit_offset": "15",
    }
    s2 = default_symbol_spec() | {
        "contract_id": "DCE.m2705",
        "wh6_code": "m2705",
        "name": "豆粕",
        "enabled": True,
        "open_offset": "20",
        "stop_offset": "10",
        "profit_offset": "30",
    }
    return {
        "bridge": "mock",
        "ctp_front": "tcp://182.254.243.31:30011",
        "broker_id": "9999",
        "trade": default_trade_settings(),
        "symbols": [s1, s2],
    }


class Batch8WorkbenchConsolidationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        from PySide6.QtWidgets import QApplication

        cls._app = QApplication.instance() or QApplication([])

    def _create_workbench(self, tmpdir: str, *, bridge: MockBridge | None = None, config: dict | None = None):
        from workbench import StrategyWorkbench

        cfg_path = Path(tmpdir) / "runtime_single.json"
        cfg_data = config if config is not None else _make_two_symbol_config()
        cfg_path.write_text(json.dumps(cfg_data, ensure_ascii=False), encoding="utf-8")
        br = bridge if bridge is not None else MockBridge(auto_fill=True)
        win = StrategyWorkbench(config_path=cfg_path, bridge=br, auto_refresh_ms=0)
        return win, cfg_path, br

    def test_symbol_toggle_uses_active_page_selection_only_and_handles_edge_cases(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            win, cfg_path, _bridge = self._create_workbench(tmpdir)
            try:
                # Select different rows on the two pages
                win.sym_table.selectRow(0)  # SHFE.au2702
                win.cfg_sym_table.selectRow(1)  # DCE.m2705

                # 1. Toggle from Workspace page -> only SHFE.au2702 changes
                win._workspace_view.quick_toggle_btn.click()
                reloaded = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertFalse(win.config["symbols"][0]["enabled"])
                self.assertTrue(win.config["symbols"][1]["enabled"])
                self.assertFalse(reloaded["symbols"][0]["enabled"])
                self.assertTrue(reloaded["symbols"][1]["enabled"])
                self.assertEqual(win.cfg_sym_table.item(0, 4).text(), "停用")
                self.assertEqual(win.cfg_sym_table.item(1, 4).text(), "启用")

                # Re-select different rows after table repopulation
                win.sym_table.selectRow(0)  # SHFE.au2702
                win.cfg_sym_table.selectRow(1)  # DCE.m2705

                # 2. Toggle from Strategy Config page -> only DCE.m2705 changes
                win._strategy_view.toggle_symbol_btn.click()
                reloaded = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertFalse(win.config["symbols"][0]["enabled"])
                self.assertFalse(win.config["symbols"][1]["enabled"])
                self.assertFalse(reloaded["symbols"][0]["enabled"])
                self.assertFalse(reloaded["symbols"][1]["enabled"])

                # 3. Empty selection on Config page does NOT fall back to Workspace page selection
                win.sym_table.selectRow(0)
                win.cfg_sym_table.clearSelection()
                win.cfg_sym_table.setCurrentCell(-1, -1)
                win._strategy_view.toggle_symbol_btn.click()
                self.assertFalse(win.config["symbols"][0]["enabled"])
                self.assertFalse(win.config["symbols"][1]["enabled"])

                # 4. Running state blocks toggle and keeps config/view untouched
                win.sym_table.selectRow(0)
                with patch.object(win._engine_ctrl, "is_running", return_value=True):
                    win._workspace_view.quick_toggle_btn.click()
                self.assertFalse(win.config["symbols"][0]["enabled"])
                self.assertEqual(win.cfg_sym_table.item(0, 4).text(), "停用")

                # 5. Disk write failure keeps in-memory config, disk file, and tables consistent
                win.sym_table.selectRow(0)
                with patch(
                    "workbench.services.config_service.save_symbols_config",
                    side_effect=OSError("disk full"),
                ):
                    win._workspace_view.quick_toggle_btn.click()
                reloaded = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertFalse(win.config["symbols"][0]["enabled"])
                self.assertFalse(reloaded["symbols"][0]["enabled"])
                self.assertEqual(win.cfg_sym_table.item(0, 4).text(), "停用")
                self.assertIn("写入合约配置失败", win.log_view.toPlainText())
            finally:
                win.close()
                self._app.processEvents()

    def test_account_refresh_vs_check_connect_reentrancy_and_closing_guards(self) -> None:
        class _CountingBridge(MockBridge):
            def __init__(self) -> None:
                super().__init__(auto_fill=True)
                self.connect_calls = 0
                self.fail_connect = False
                self.paused = False
                self.reset_pause_calls = 0

            def connect(self) -> BridgeStatus:
                self.connect_calls += 1
                if self.fail_connect:
                    raise BridgeError("sim terminal unreachable")
                return super().connect()

            def get_status(self) -> BridgeStatus:
                st = super().get_status()
                if self.paused:
                    return BridgeStatus(
                        bridge_name=st.bridge_name,
                        connected=st.connected,
                        ready=False,
                        account_id=st.account_id,
                        account_connected=st.account_connected,
                        message="watchdog paused",
                        details={
                            "watchdog": {
                                "paused": True,
                                "requires_manual": True,
                                "paused_reason": "timeout isolation",
                            }
                        },
                    )
                return st

            def reset_recovery_pause(self) -> None:
                self.reset_pause_calls += 1
                self.paused = False

        with tempfile.TemporaryDirectory() as tmpdir:
            br = _CountingBridge()
            win, _cfg_path, _ = self._create_workbench(tmpdir, bridge=br)
            try:
                # Button labels distinguish refresh vs check-and-connect
                self.assertEqual(win._header_bar.refresh_btn.text(), "刷新账户")
                self.assertEqual(win._diagnostics_view.check_account_btn.text(), "检测并尝试连接")

                # Disconnect and click top-bar "刷新账户": must NOT call connect(), resume pause, or start engine
                br.disconnect()
                br.paused = True
                br.connect_calls = 0
                win._header_bar.refresh_btn.click()
                self.assertEqual(br.connect_calls, 0)
                self.assertEqual(br.reset_pause_calls, 0)
                self.assertFalse(win._engine_ctrl.is_running())

                # Both top-bar and diagnostics resume_pause buttons share alert.can_resume_pause state
                self.assertTrue(win._header_bar.resume_pause_btn.isEnabled())
                self.assertTrue(win._diagnostics_view.resume_pause_btn.isEnabled())

                # Diagnostics "检测并尝试连接" attempts connect and logs failure reason on error
                br.fail_connect = True
                win._diagnostics_view.check_account_btn.click()
                self.assertEqual(br.connect_calls, 1)
                self.assertIn("sim terminal unreachable", win.log_view.toPlainText())
                self.assertTrue(win._diagnostics_view.check_account_btn.isEnabled())

                # Re-entrancy guard prevents overlapping check_account_connection calls
                nested_calls = 0
                orig_check = win._account_service.check_account_connection

                def _reentrant_check(*args, **kwargs):
                    nonlocal nested_calls
                    nested_calls += 1
                    self.assertFalse(win._diagnostics_view.check_account_btn.isEnabled())
                    # Simulated second click while first check is still running
                    win._diagnostics_view.check_account_btn.click()
                    win.check_account_connection(attempt_connect=True, blocking=True)
                    return orig_check(*args, **kwargs)

                br.fail_connect = False
                with patch.object(win._account_service, "check_account_connection", side_effect=_reentrant_check):
                    rep = win.check_account_connection(attempt_connect=True, blocking=True)
                self.assertEqual(nested_calls, 1)
                self.assertEqual(rep.state, AccountConnectionState.CONNECTED)
                self.assertTrue(win._diagnostics_view.check_account_btn.isEnabled())

                # Closing guard blocks new refresh/check/resume/reconcile calls once shutdown begins
                win._engine_ctrl.closing_pending = True
                with (
                    patch.object(win._account_service, "fetch_snapshot") as mock_fetch,
                    patch.object(win._account_service, "check_account_connection") as mock_check,
                    patch.object(win._account_service, "reconcile_and_resume_pause") as mock_resume,
                ):
                    win.refresh_account_snapshot(blocking=True)
                    win._header_bar.refresh_btn.click()
                    win.check_account_connection(attempt_connect=True, blocking=True)
                    self.assertFalse(win.reconcile_and_resume_pause(interactive=False))
                    self.assertFalse(win.trigger_immediate_reconcile())
                mock_fetch.assert_not_called()
                mock_check.assert_not_called()
                mock_resume.assert_not_called()
                win._engine_ctrl.closing_pending = False
            finally:
                win.close()
                self._app.processEvents()

    def test_strategy_params_panel_roundtrip_edge_cases_and_save_failure(self) -> None:
        from workbench.strategy_params_panel import StrategyParametersPanel

        panel = StrategyParametersPanel()
        self.assertEqual(len(panel.parameter_fields), 30)
        self.assertEqual(len(panel.parameter_switches), 26)

        # Load settings with custom values + unknown key that must round-trip untouched
        initial = default_trade_settings() | {
            "max_volume": 7,
            "risk_per_trade_ratio": "0.005",
            "half_close_enabled": False,
            "half_stage2": True,
            "first_minute_jump_block_enabled": False,
            "first_minute_hysteresis_enabled": True,
            "custom_unknown_flag": "keep_me",
        }
        panel.load_settings(initial)
        self.assertFalse(panel.revert_button.isEnabled())
        self.assertIn("当前无未保存修改", panel.dirty_label.text())

        # Cross-switch dependent enablement rules
        self.assertFalse(panel.parameter_fields["half_stage2_trigger_ratio"].isEnabled())
        self.assertTrue(panel.parameter_fields["first_minute_observation_seconds"].isEnabled())
        panel.parameter_switches["half_close_enabled"].setChecked(True)
        self.assertTrue(panel.parameter_fields["half_stage2_trigger_ratio"].isEnabled())
        panel.parameter_switches["first_minute_hysteresis_enabled"].setChecked(False)
        self.assertFalse(panel.parameter_fields["first_minute_observation_seconds"].isEnabled())

        # Valid zero values & disabled switch round-trip
        panel.parameter_fields["max_net_loss_stops"].setText("0")
        panel.parameter_fields["trailing_activate_ratio"].setText("0")
        panel.parameter_fields["max_quote_age_seconds"].setText("0")
        panel.parameter_switches["protect_80_enabled"].setChecked(False)
        collected = panel.collect_settings()
        self.assertEqual(collected["max_net_loss_stops"], 0)
        self.assertEqual(collected["trailing_activate_ratio"], "0")
        self.assertEqual(collected["max_quote_age_seconds"], "0")
        self.assertFalse(collected["protect_80_enabled"])
        self.assertEqual(collected["custom_unknown_flag"], "keep_me")

        # Revert restores user's loaded baseline (not defaults)
        panel.revert_changes()
        self.assertEqual(panel.parameter_fields["max_volume"].text(), "7")
        self.assertFalse(panel.revert_button.isEnabled())

        # Restore defaults fills Core defaults without overwriting baseline until save
        panel.reset_defaults_button.click()
        self.assertEqual(panel.parameter_fields["max_volume"].text(), str(default_trade_settings()["max_volume"]))
        self.assertTrue(panel.revert_button.isEnabled())
        self.assertEqual(panel.collect_settings()["custom_unknown_flag"], "keep_me")
        panel.revert_changes()
        self.assertEqual(panel.parameter_fields["max_volume"].text(), "7")

        # Invalid inputs rejected: NaN, empty, bad decimal, negative int, ratio > 1, collapsed card auto-expands
        card4 = panel._field_cards["entry_slip_ratio"]
        card4._toggle.setChecked(False)  # collapse card 4
        self.assertTrue(card4._collapsed)
        for key, bad_val in (
            ("entry_slip_ratio", "NaN"),
            ("entry_slip_ratio", "Infinity"),
            ("entry_slip_ratio", ""),
            ("entry_slip_ratio", "1.2.3"),
            ("entry_slip_ratio", "1.05"),
            ("max_volume", "-1"),
            ("max_volume", "2.5"),
        ):
            emitted: list[dict] = []
            panel.load_settings(initial)
            if key == "entry_slip_ratio":
                card4._toggle.setChecked(False)
            panel.parameter_fields[key].setText(bad_val)
            panel.save_requested.connect(emitted.append)
            try:
                panel.save_button.click()
            finally:
                panel.save_requested.disconnect(emitted.append)
            self.assertEqual(emitted, [], f"expected validation failure for {key}={bad_val!r}")
            self.assertTrue(bool(panel.parameter_fields[key].property("invalid")))
            if key == "entry_slip_ratio":
                self.assertFalse(card4._collapsed)

        # Save failure in workbench keeps dirty state active and preserves original config
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = _make_two_symbol_config()
            cfg["trade"] = dict(initial)
            win, cfg_path, _ = self._create_workbench(tmpdir, config=cfg)
            try:
                wp = win.strategy_params_panel
                wp.parameter_fields["max_volume"].setText("15")
                with patch(
                    "workbench.services.config_service.save_trade_config",
                    side_effect=OSError("readonly disk"),
                ):
                    wp.save_button.click()
                self.assertIn("已修改", wp.dirty_label.text())
                self.assertTrue(wp.revert_button.isEnabled())
                self.assertIn("未保存", wp.feedback_label.text())
                self.assertEqual(win.config["trade"]["max_volume"], 7)

                # Subsequent successful save persists edited value and preserves unknown key
                wp.save_button.click()
                self.assertIn("当前无未保存修改", wp.dirty_label.text())
                reloaded = json.loads(cfg_path.read_text(encoding="utf-8"))
                self.assertEqual(reloaded["trade"]["max_volume"], 15)
                self.assertEqual(reloaded["trade"]["custom_unknown_flag"], "keep_me")
            finally:
                win.close()
                self._app.processEvents()


if __name__ == "__main__":
    unittest.main()
