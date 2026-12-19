"""Tests for workbench scaling/layout, removal of dry-run mode, and user account connection detection."""

from __future__ import annotations

from decimal import Decimal
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bridges.mock import MockBridge
from bridges.wh6 import WH6Bridge
from bridges.wh6.guard import WH6AccountProbe, WH6SafetyError, inspect_wh6_account_connection, verify_simulation_process
from contracts import (
    AccountConnectionState,
    AccountSnapshot,
    BridgeError,
    BridgeStatus,
    OrderIntent,
)
from workbench import create_bridge


class LiveModeDefaultTests(unittest.TestCase):
    def test_defaults_are_live_execution_across_factory_models_and_wh6(self) -> None:
        from contracts import load_app_config

        cfg_path = Path(__file__).resolve().parents[1] / "config" / "runtime.json"
        cfg = load_app_config(cfg_path).config

        mock_bridge = create_bridge("mock", cfg)
        self.assertFalse(mock_bridge.dry_run)
        self.assertFalse(mock_bridge.get_status().dry_run)

        wh6_bridge = create_bridge("wh6", cfg)
        self.assertFalse(wh6_bridge.dry_run)
        self.assertFalse(wh6_bridge.get_status().dry_run)

        direct_wh6 = WH6Bridge(auto_start_watchdog=False)
        self.assertFalse(direct_wh6.dry_run)

        default_status = BridgeStatus(connected=True, ready=True, bridge_name="wh6")
        self.assertFalse(default_status.dry_run)


class WH6AccountConnectionDetectionTests(unittest.TestCase):
    def _make_bridge(self, tmpdir: str, *, expected_account: str | None = None) -> WH6Bridge:
        return WH6Bridge(
            pid=2002,
            credentials_file=str(Path(tmpdir) / "nonexistent_creds.json"),
            expected_account=expected_account,
            auto_start_watchdog=False,
        )

    def test_guard_distinguishes_not_logged_in_simulation_main_window(self) -> None:
        with (
            patch("bridges.wh6.guard.psutil.Process") as proc_cls,
            patch("bridges.wh6.guard.win32gui.EnumWindows") as enum_mock,
            patch("bridges.wh6.guard.win32process.GetWindowThreadProcessId", return_value=(1, 2002)),
            patch("bridges.wh6.guard.win32gui.IsWindowVisible", return_value=True),
            patch("bridges.wh6.guard.win32gui.GetClassName", return_value="Afx:MainWnd"),
            patch("bridges.wh6.guard.read_window_text", return_value="文华财经wh6 ver6.8.964 模拟"),
        ):
            proc_cls.return_value.exe.return_value = r"D:\wh6模拟版\mytrader_wh.exe"
            enum_mock.side_effect = lambda cb, _: cb(12345, None)

            probe = inspect_wh6_account_connection(2002)
            self.assertTrue(probe.process_running)
            self.assertFalse(probe.account_logged_in)
            self.assertTrue(probe.simulation_verified)
            self.assertIn("尚未登录", probe.message)

            with self.assertRaises(WH6SafetyError) as ctx:
                verify_simulation_process(2002)
            self.assertIn("尚未登录用户交易账户", str(ctx.exception))

    def test_wh6_bridge_check_account_connection_states(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bridge = self._make_bridge(tmp, expected_account="12345678")

            # 1. Process not running -> DISCONNECTED
            with patch(
                "bridges.wh6.bridge.inspect_wh6_account_connection",
                return_value=WH6AccountProbe(
                    process_running=False,
                    account_logged_in=False,
                    account_matched=False,
                    simulation_verified=False,
                    message="未找到运行中的 mytrader_wh.exe 进程",
                ),
            ):
                rep = bridge.check_account_connection()
                self.assertEqual(rep.state, AccountConnectionState.DISCONNECTED)
                self.assertFalse(rep.account_connected)
                self.assertFalse(rep.trading_ready)

            # 2. Running but not logged in -> NOT_LOGGED_IN
            with patch(
                "bridges.wh6.bridge.inspect_wh6_account_connection",
                return_value=WH6AccountProbe(
                    process_running=True,
                    account_logged_in=False,
                    account_matched=False,
                    simulation_verified=True,
                    pid=2002,
                    login_dialog_open=True,
                    message="进程 2002 已打开 WH6 登录窗口，请完成用户交易账户登录",
                ),
            ):
                rep = bridge.check_account_connection()
                self.assertEqual(rep.state, AccountConnectionState.NOT_LOGGED_IN)
                self.assertTrue(rep.process_running)
                self.assertFalse(rep.account_connected)
                self.assertFalse(rep.trading_ready)

            # 3. Logged into wrong account -> ACCOUNT_MISMATCH
            with patch(
                "bridges.wh6.bridge.inspect_wh6_account_connection",
                return_value=WH6AccountProbe(
                    process_running=True,
                    account_logged_in=True,
                    account_matched=False,
                    simulation_verified=True,
                    pid=2002,
                    masked_account="9999****00",
                    expected_account="12345678",
                    message="进程 2002 登录账号 9999****00 与预期账号不匹配",
                ),
            ):
                rep = bridge.check_account_connection()
                self.assertEqual(rep.state, AccountConnectionState.ACCOUNT_MISMATCH)
                self.assertFalse(rep.account_connected)
                self.assertFalse(rep.trading_ready)

            # 4. Logged in + matched, account window not open -> PARTIAL
            with patch(
                "bridges.wh6.bridge.inspect_wh6_account_connection",
                return_value=WH6AccountProbe(
                    process_running=True,
                    account_logged_in=True,
                    account_matched=True,
                    simulation_verified=True,
                    pid=2002,
                    masked_account="1234****78",
                    expected_account="12345678",
                    account_window_open=False,
                    account_window_minimized=False,
                    equity=Decimal("500000"),
                    available=Decimal("450000"),
                ),
            ):
                rep = bridge.check_account_connection()
                self.assertEqual(rep.state, AccountConnectionState.PARTIAL)
                self.assertTrue(rep.account_connected)
                self.assertFalse(rep.trading_ready)
                self.assertFalse(rep.account_window_open)

            # 5. Logged in + matched, account window minimized -> PARTIAL
            with patch(
                "bridges.wh6.bridge.inspect_wh6_account_connection",
                return_value=WH6AccountProbe(
                    process_running=True,
                    account_logged_in=True,
                    account_matched=True,
                    simulation_verified=True,
                    pid=2002,
                    masked_account="1234****78",
                    expected_account="12345678",
                    account_window_open=True,
                    account_window_minimized=True,
                    equity=Decimal("500000"),
                    available=Decimal("450000"),
                ),
            ):
                rep = bridge.check_account_connection()
                self.assertEqual(rep.state, AccountConnectionState.PARTIAL)
                self.assertTrue(rep.account_connected)
                self.assertFalse(rep.trading_ready)
                self.assertTrue(rep.account_window_minimized)

            # 6. Fully connected & ready -> CONNECTED (requires full funds + risk_ratio + snapshot tables)
            with patch(
                "bridges.wh6.bridge.inspect_wh6_account_connection",
                return_value=WH6AccountProbe(
                    process_running=True,
                    account_logged_in=True,
                    account_matched=True,
                    simulation_verified=True,
                    pid=2002,
                    masked_account="1234****78",
                    expected_account="12345678",
                    account_window_open=True,
                    account_window_minimized=False,
                    equity=Decimal("500000"),
                    available=Decimal("450000"),
                    risk_ratio=Decimal("0.10"),
                ),
            ):
                # Without an actual snapshot, table readability must NOT be inferred from window presence
                rep_no_snap = bridge.check_account_connection()
                self.assertEqual(rep_no_snap.state, AccountConnectionState.PARTIAL)
                self.assertFalse(rep_no_snap.trading_ready)
                self.assertFalse(rep_no_snap.positions_readable)
                self.assertFalse(rep_no_snap.orders_readable)

                snap = AccountSnapshot(
                    captured_at="2026-12-18T10:00:00+08:00",
                    equity=Decimal("500000"),
                    available=Decimal("450000"),
                    risk_ratio=Decimal("0.10"),
                    positions=[],
                    orders=[],
                    trades=[],
                )
                rep = bridge.check_account_connection(snapshot=snap)
                self.assertEqual(rep.state, AccountConnectionState.CONNECTED)
                self.assertTrue(rep.account_connected)
                self.assertTrue(rep.trading_ready)
                self.assertTrue(rep.funds_readable)
                self.assertTrue(rep.positions_readable)
                self.assertTrue(rep.orders_readable)

            # 7. Recovery auth_blocked / manual pause -> UNHEALTHY
            bridge._recovery.state.paused = True
            bridge._recovery.state.requires_manual = True
            bridge._recovery.state.auth_blocked = True
            bridge._recovery.state.paused_reason = "需要验证码"
            with patch(
                "bridges.wh6.bridge.inspect_wh6_account_connection",
                return_value=WH6AccountProbe(
                    process_running=True,
                    account_logged_in=True,
                    account_matched=True,
                    simulation_verified=True,
                    pid=2002,
                    masked_account="1234****78",
                    account_window_open=True,
                    equity=Decimal("500000"),
                ),
            ):
                rep = bridge.check_account_connection()
                self.assertEqual(rep.state, AccountConnectionState.UNHEALTHY)
                self.assertFalse(rep.trading_ready)

    def test_mock_bridge_account_connection_checks(self) -> None:
        bridge = MockBridge(account_id="ACC-001")
        rep0 = bridge.check_account_connection()
        self.assertEqual(rep0.state, AccountConnectionState.DISCONNECTED)
        self.assertFalse(rep0.account_connected)

        bridge.connect()
        rep1 = bridge.check_account_connection()
        self.assertEqual(rep1.state, AccountConnectionState.CONNECTED)
        self.assertTrue(rep1.account_connected)
        self.assertTrue(rep1.trading_ready)
        self.assertEqual(rep1.account_id, "ACC-001")

        bridge.account_id = ""
        rep2 = bridge.check_account_connection()
        self.assertEqual(rep2.state, AccountConnectionState.NOT_LOGGED_IN)
        self.assertFalse(rep2.account_connected)


class WorkbenchScalingLiveAndAccountCheckTests(unittest.TestCase):
    def _ensure_qt(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6.QtCore import QRect
            from PySide6.QtWidgets import QApplication, QWidget
            from workbench import StrategyWorkbench
        except ImportError:
            self.skipTest("PySide6 is not installed")
            return None
        app = QApplication.instance() or QApplication([])
        return app, QRect, QWidget, StrategyWorkbench

    def test_workbench_removes_dry_run_and_fits_small_scaled_screen(self) -> None:
        qt = self._ensure_qt()
        if qt is None:
            return
        app, QRect, QWidget, StrategyWorkbench = qt
        from contracts import load_app_config

        base_cfg = load_app_config(Path(__file__).resolve().parents[1] / "config" / "runtime.json").config

        with tempfile.TemporaryDirectory() as tmp:
            tmp_cfg = Path(tmp) / "symbols_sim.json"
            tmp_cfg.write_text(json.dumps(base_cfg, ensure_ascii=False), encoding="utf-8")

            win = StrategyWorkbench(config_path=tmp_cfg, bridge_name="mock", auto_refresh_ms=0)
            try:
                # Dry-run UI controls removed, live execution active by default
                self.assertFalse(hasattr(win, "mode_combo"))
                self.assertFalse(hasattr(win, "mode_badge"))
                self.assertFalse(win._bridge.dry_run)
                self.assertFalse(win._bridge.get_status().dry_run)

                # Diagnostics explicitly report live execution & account connection status
                diag_map = {
                    win.diag_table.item(r, 0).text(): win.diag_table.item(r, 1).text()
                    for r in range(win.diag_table.rowCount())
                }
                self.assertEqual(diag_map["执行模式"], "实单执行 (LIVE)")
                self.assertIn("CONNECTED", diag_map["用户账户连接状态"])

                # Simulate 1920x1080 @ 150% DPI scaling (available 1280x672):
                # window must clamp inside availableGeometry and long errors must not inflate header width
                small_screen = MagicMock()
                small_screen.availableGeometry.return_value = QRect(0, 0, 1280, 672)
                with patch.object(win, "screen", return_value=small_screen):
                    win._apply_initial_geometry()
                self.assertLessEqual(win.width(), 1280)
                self.assertLessEqual(win.height(), 672)

                top = win.findChild(QWidget, "workspaceTop")
                assert top is not None
                width_before = top.minimumSizeHint().width()
                win._on_account_refresh_failed(
                    "未找到运行中的 mytrader_wh.exe 进程 — " + ("超长错误详情" * 20)
                )
                app.processEvents()
                width_after = top.minimumSizeHint().width()
                self.assertEqual(width_after, width_before)
                # Disconnected error must clear stale funds and flip account button to error state
                self.assertEqual(win.bridge_account_btn.property("connState"), "error")
                self.assertIn("--", win.funds_label.text())
            finally:
                win.close()
                app.processEvents()

    def test_workbench_blocks_start_engine_when_account_not_connected(self) -> None:
        qt = self._ensure_qt()
        if qt is None:
            return
        app, _QRect, _QWidget, StrategyWorkbench = qt
        from contracts import load_app_config

        base_cfg = load_app_config(Path(__file__).resolve().parents[1] / "config" / "runtime.json").config

        class _UnconnectedBridge(MockBridge):
            def connect(self) -> BridgeStatus:
                raise BridgeError("未找到运行中的 mytrader_wh.exe 进程", code="E_WH6_SAFETY")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_cfg = Path(tmp) / "symbols_sim.json"
            tmp_cfg.write_text(json.dumps(base_cfg, ensure_ascii=False), encoding="utf-8")

            win = StrategyWorkbench(config_path=tmp_cfg, bridge=_UnconnectedBridge(), auto_refresh_ms=0)
            try:
                started = win.start_engine(interactive=False)
                app.processEvents()
                # D09: DISCONNECTED allows starting strategy engine into auto-prepare/recovery mode
                self.assertTrue(started)
                self.assertIsNotNone(win._worker)
                self.assertEqual(win.bridge_account_btn.property("connState"), "error")
                self.assertIn("未连接", win.bridge_account_btn.text())
            finally:
                win.stop_engine()
                if win._worker is not None:
                    win._worker.wait(2000)
                win.close()
                app.processEvents()

    def test_workbench_blocks_start_engine_when_terminal_open_but_not_logged_in(self) -> None:
        qt = self._ensure_qt()
        if qt is None:
            return
        app, _QRect, _QWidget, StrategyWorkbench = qt
        from contracts import load_app_config

        base_cfg = load_app_config(Path(__file__).resolve().parents[1] / "config" / "runtime.json").config

        # Connected terminal with empty account_id -> NOT_LOGGED_IN
        bridge = MockBridge(account_id="")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_cfg = Path(tmp) / "symbols_sim.json"
            tmp_cfg.write_text(json.dumps(base_cfg, ensure_ascii=False), encoding="utf-8")

            win = StrategyWorkbench(config_path=tmp_cfg, bridge=bridge, auto_refresh_ms=0)
            try:
                report = win.check_account_connection(attempt_connect=True, blocking=True)
                self.assertEqual(report.state, AccountConnectionState.NOT_LOGGED_IN)
                self.assertFalse(report.account_connected)
                self.assertEqual(win.bridge_account_btn.property("connState"), "error")
                self.assertIn("未登录", win.bridge_account_btn.text())

                started = win.start_engine(interactive=False)
                # D09: NOT_LOGGED_IN allows starting strategy into auto-prepare/recovery mode
                self.assertTrue(started)
                self.assertIsNotNone(win._worker)
                win.stop_engine()
                if win._worker is not None:
                    win._worker.wait(2000)
                app.processEvents()

                # Once user logs in (account_id populated), detection switches to CONNECTED
                bridge.account_id = "151*****896"
                report2 = win.check_account_connection(attempt_connect=True, blocking=True)
                self.assertEqual(report2.state, AccountConnectionState.CONNECTED)
                self.assertTrue(report2.account_connected)
                self.assertEqual(win.bridge_account_btn.property("connState"), "ok")
                self.assertIn("151*****896", win.bridge_account_btn.text())
            finally:
                win.close()
                app.processEvents()


if __name__ == "__main__":
    unittest.main()
