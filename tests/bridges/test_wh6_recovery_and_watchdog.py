"""Offline tests for WH6 RecoveryManager, Watchdog, and Executor UI tree wiring."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from bridges.wh6 import RecoveryConfig, WH6Bridge, WH6RecoveryManager, WH6Watchdog
from bridges.wh6.executor import WH6Executor, _set_text_fast
from bridges.wh6.guard import WH6ProcessInfo, WH6SafetyError
from bridges.wh6.ui_tree import DialogObservation, load_ui_map
from contracts import BridgeError, OrderIntent

_BJ = timezone(timedelta(hours=8))


def _fake_proc(pid: int = 1234) -> WH6ProcessInfo:
    return WH6ProcessInfo(
        pid=pid,
        exe_path=r"D:\wh6模拟版\mytrader_wh.exe",
        main_hwnd=100,
        wh6_version="6.8.964",
        masked_account="151*****896",
        caption="文华财经 WH6 模拟",
    )


class WH6RecoveryAndWatchdogTests(unittest.TestCase):
    def test_non_trading_silent_idle_and_trading_relaunch(self) -> None:
        launched = []

        def _fail_verify(_pid):
            raise WH6SafetyError("no process")

        def _fake_launch(**_kwargs):
            launched.append(True)
            return _fake_proc(5678)

        # Sunday 12:00 -> non-trading silent idle, does not launch
        mgr_idle = WH6RecoveryManager(
            config=RecoveryConfig(max_retries=2, retry_cooldown_seconds=0.0, non_trading_silent=True),
            verify_fn=_fail_verify,
            launch_fn=_fake_launch,
            now_fn=lambda: datetime(2026, 12, 13, 12, 0, tzinfo=_BJ),
        )
        self.assertEqual(mgr_idle.recover_step(), "IDLE_NON_TRADING")
        self.assertEqual(launched, [])

        # Monday 10:00 -> trading session -> relaunches
        mgr_trade = WH6RecoveryManager(
            config=RecoveryConfig(max_retries=2, retry_cooldown_seconds=0.0, non_trading_silent=True),
            verify_fn=_fail_verify,
            launch_fn=_fake_launch,
            now_fn=lambda: datetime(2026, 12, 14, 10, 0, tzinfo=_BJ),
        )
        self.assertEqual(mgr_trade.recover_step(), "RECOVERED")
        self.assertEqual(len(launched), 1)
        self.assertEqual(mgr_trade.pid, 5678)

    def test_captcha_pauses_immediately_and_blocks_bridge_orders(self) -> None:
        def _fail_verify(_pid):
            raise WH6SafetyError("no process")

        def _captcha_launch(**_kwargs):
            raise BridgeError("需要验证码", code="E_CAPTCHA_REQUIRED")

        mgr = WH6RecoveryManager(
            config=RecoveryConfig(max_retries=3, retry_cooldown_seconds=0.0, non_trading_silent=False),
            verify_fn=_fail_verify,
            launch_fn=_captcha_launch,
            now_fn=lambda: datetime(2026, 12, 14, 10, 0, tzinfo=_BJ),
        )
        self.assertEqual(mgr.recover_step(), "PAUSED")
        self.assertTrue(mgr.state.paused)
        self.assertTrue(mgr.state.requires_manual)

        bridge = WH6Bridge(dry_run=True, auto_start_watchdog=False)
        bridge._recovery = mgr
        with self.assertRaises(BridgeError) as ctx:
            bridge.submit_order(OrderIntent(contract="CFFEX.IF2701", side="BUY", offset="OPEN", quantity=1))
        self.assertEqual(ctx.exception.code, "E_WH6_PAUSED")

        bridge.reset_recovery_pause()
        self.assertFalse(bridge.get_watchdog_status()["paused"])

    def test_safe_popup_dismissed_and_unknown_popup_pauses_after_retries(self) -> None:
        dismissed = []
        dialogs = [
            DialogObservation(
                hwnd=501,
                title="版本更新提示",
                class_name="#32770",
                body_texts=("发现最新版本",),
                buttons={"关闭": 11},
            )
        ]

        mgr = WH6RecoveryManager(
            config=RecoveryConfig(max_retries=2, retry_cooldown_seconds=0.0),
            verify_fn=lambda _pid: _fake_proc(),
            collect_dialogs_fn=lambda _pid: list(dialogs),
            dismiss_fn=lambda dlg, btn: dismissed.append((dlg.hwnd, btn)) is None or True,
            now_fn=lambda: datetime(2026, 12, 14, 10, 0, tzinfo=_BJ),
        )
        self.assertEqual(mgr.recover_step(), "HEALTHY")
        self.assertEqual(dismissed, [(501, "关闭")])

        # Unknown popup stays observable in UNKNOWN_POPUP without permanently pausing watchdog
        dialogs[:] = [
            DialogObservation(
                hwnd=601,
                title="陌生对话框",
                class_name="#32770",
                body_texts=("未分类提示",),
                buttons={"确定": 22},
            )
        ]
        self.assertEqual(mgr.recover_step(), "UNKNOWN_POPUP")
        self.assertFalse(mgr.state.paused)
        self.assertEqual(mgr.recover_step(), "UNKNOWN_POPUP")
        self.assertTrue(mgr.state.auto_recovering)
        # Once popup disappears, watchdog automatically returns to HEALTHY
        dialogs.clear()
        self.assertEqual(mgr.recover_step(), "HEALTHY")
        self.assertFalse(mgr.state.auto_recovering)

    def test_watchdog_probe_runs_recovery_serially_and_detects_op_timeout(self) -> None:
        serialized_calls = 0
        dialogs = [
            DialogObservation(
                hwnd=701,
                title="温馨提示",
                class_name="#32770",
                body_texts=("今日不再弹出",),
                buttons={"我知道了": 31},
            )
        ]
        mgr = WH6RecoveryManager(
            config=RecoveryConfig(check_interval_seconds=0.2, operation_timeout_seconds=0.01),
            verify_fn=lambda _pid: _fake_proc(),
            collect_dialogs_fn=lambda _pid: list(dialogs),
            dismiss_fn=lambda _dlg, _btn: dialogs.clear() is None or True,
        )

        def _serial(fn):
            nonlocal serialized_calls
            serialized_calls += 1
            return fn()

        wd = WH6Watchdog(
            recovery=mgr,
            run_serialized=_serial,
            verify_fn=lambda _pid: _fake_proc(),
            collect_dialogs_fn=lambda _pid: list(dialogs),
        )
        wd.mark_operation_start("submit_order:CFFEX.IF2701")
        import time

        time.sleep(0.03)
        res_timeout = wd.probe_once()
        wd.mark_operation_end()

        self.assertEqual(res_timeout, "OPERATION_TIMEOUT")
        self.assertFalse(mgr.state.healthy)
        self.assertTrue(any("超时" in a for a in mgr.state.alerts))

        # Once the timed-out op finishes, the next probe sweeps the pending dialog serially.
        res = wd.probe_once()
        self.assertEqual(res, "HEALTHY")
        self.assertEqual(serialized_calls, 1)
        self.assertEqual(dialogs, [])
        self.assertTrue(mgr.state.healthy)

    def test_executor_resolves_controls_from_ui_map_and_sweeps_popups(self) -> None:
        ui_map = load_ui_map()
        executor = WH6Executor(pid=1234, ui_map=ui_map)
        self.assertEqual(executor._aid("contract_edit", 999, use_fallback=True), 1001)
        self.assertEqual(executor._aid("lots_edit", 999), 1976)
        self.assertEqual(executor._aid("buy_open_btn", 999), 2026)
        self.assertEqual(executor._aid("close_btn", 999), 3520)
        self.assertEqual(executor._aid("cancel_btn", 999), 1994)

        # Blocking critical alert in _prepare raises WH6SafetyError immediately
        alert_dlg = DialogObservation(
            hwnd=888,
            title="交易回报",
            class_name="#32770",
            body_texts=("可用资金不足",),
            buttons={"确定": 1},
        )
        with (
            patch("bridges.wh6.executor.verify_simulation_process", return_value=_fake_proc()),
            patch("bridges.wh6.executor.collect_dialogs", return_value=[alert_dlg]),
        ):
            with self.assertRaises(WH6SafetyError) as ctx:
                executor._prepare()
            self.assertIn("critical_trading_alert", str(ctx.exception))

    def test_fast_input_priority_and_fallback_order(self) -> None:
        calls: list[str] = []

        # 1) UIA ValuePattern succeeds -> does not touch clipboard or SendInput
        with (
            patch("bridges.wh6.executor._set_via_uia_value", side_effect=lambda *a, **kw: calls.append("UIA") or True),
            patch("bridges.wh6.executor._read_control_text", return_value="y2701"),
            patch("bridges.wh6.executor._set_via_clipboard", side_effect=lambda *a, **kw: calls.append("CLIP") or True),
            patch("bridges.wh6.executor._send_text", side_effect=lambda *a, **kw: calls.append("SEND")),
        ):
            mode = _set_text_fast(101, "y2701", press_enter=True, case_insensitive=True)
        self.assertEqual(mode, "UIA_VALUE")
        self.assertEqual(calls, ["UIA"])

        # 2) UIA fails -> Clipboard succeeds
        calls.clear()
        with (
            patch("bridges.wh6.executor._set_via_uia_value", side_effect=lambda *a, **kw: calls.append("UIA") or False),
            patch("bridges.wh6.executor._set_via_clipboard", side_effect=lambda *a, **kw: calls.append("CLIP") or True),
            patch("bridges.wh6.executor._read_control_text", return_value="3"),
            patch("bridges.wh6.executor._send_text", side_effect=lambda *a, **kw: calls.append("SEND")),
        ):
            mode = _set_text_fast(102, "3")
        self.assertEqual(mode, "CLIPBOARD")
        self.assertEqual(calls, ["UIA", "CLIP"])

        # 3) Both UIA and Clipboard fail -> SendInput fallback
        calls.clear()
        with (
            patch("bridges.wh6.executor._set_via_uia_value", side_effect=lambda *a, **kw: calls.append("UIA") or False),
            patch(
                "bridges.wh6.executor._set_via_clipboard", side_effect=lambda *a, **kw: calls.append("CLIP") or False
            ),
            patch("bridges.wh6.executor._send_text", side_effect=lambda *a, **kw: calls.append("SEND")),
        ):
            mode = _set_text_fast(103, "ru2701")
        self.assertEqual(mode, "SEND_TEXT")
        self.assertEqual(calls, ["UIA", "CLIP", "SEND"])

    def test_auto_relaunch_disabled_never_launches_or_starts_watchdog_during_trading_hours(self) -> None:
        launch_calls = 0

        def _launch(**_kwargs):
            nonlocal launch_calls
            launch_calls += 1
            return _fake_proc(7777)

        # 1) RecoveryManager: missing process during trading hours -> IDLE_WAIT_STRATEGY_START (no launch)
        mgr = WH6RecoveryManager(
            config=RecoveryConfig(enabled=True, non_trading_silent=True),
            verify_fn=lambda _pid: (_ for _ in ()).throw(WH6SafetyError("未找到进程")),
            launch_fn=_launch,
            now_fn=lambda: datetime(2026, 12, 14, 10, 0, tzinfo=_BJ),
            auto_relaunch_enabled=False,
        )
        self.assertEqual(mgr.recover_step(), "IDLE_WAIT_STRATEGY_START")
        self.assertEqual(launch_calls, 0)
        self.assertFalse(mgr.state.auto_recovering)
        self.assertFalse(mgr.state.healthy)

        # 2) RecoveryManager: disconnect popup during trading hours -> logged, NO relaunch
        disc_dlg = DialogObservation(
            hwnd=901,
            title="提示",
            class_name="#32770",
            body_texts=("网络连接断开，请重新登录",),
            buttons={"确定": 1},
        )
        mgr_disc = WH6RecoveryManager(
            config=RecoveryConfig(enabled=True, non_trading_silent=True),
            verify_fn=lambda _pid: _fake_proc(),
            collect_dialogs_fn=lambda _pid: [disc_dlg],
            launch_fn=_launch,
            now_fn=lambda: datetime(2026, 12, 14, 10, 0, tzinfo=_BJ),
            auto_relaunch_enabled=False,
        )
        self.assertEqual(mgr_disc.recover_step(), "ALERT_LOGGED")
        self.assertEqual(launch_calls, 0)

        # 3) Watchdog: missing process with auto_relaunch_enabled=False -> does not call serialized recovery
        serialized_calls = 0

        def _serial(fn, **_kw):
            nonlocal serialized_calls
            serialized_calls += 1
            return fn()

        wd = WH6Watchdog(
            recovery=mgr,
            run_serialized=_serial,
            verify_fn=lambda _pid: (_ for _ in ()).throw(WH6SafetyError("未找到进程")),
        )
        self.assertEqual(wd.probe_once(), "IDLE_WAIT_STRATEGY_START")
        self.assertEqual(serialized_calls, 0)
        self.assertEqual(launch_calls, 0)

        # 4) WH6Bridge: connect/launch failures before strategy start do NOT start watchdog
        bridge = WH6Bridge(pid=4242, auto_start_watchdog=True, auto_relaunch_enabled=False)
        with (
            patch("bridges.wh6.bridge.verify_simulation_process", side_effect=WH6SafetyError("WH6 进程未运行")),
            patch.object(bridge._watchdog, "start") as start_wd,
        ):
            with self.assertRaises(BridgeError):
                bridge.connect()
            start_wd.assert_not_called()
            self.assertFalse(bridge._recovery.state.auto_recovering)
            self.assertEqual(bridge._recovery.state.last_action, "IDLE_WAIT_STRATEGY_START")
            self.assertFalse(bridge.get_watchdog_status()["auto_relaunch_enabled"])

        with (
            patch(
                "bridges.wh6.bridge.launch_and_login_wh6",
                side_effect=BridgeError("登录超时", code="E_WH6_LAUNCH_TIMEOUT"),
            ),
            patch.object(bridge._watchdog, "start") as start_wd,
        ):
            with self.assertRaises(BridgeError):
                bridge.launch_and_login()
            start_wd.assert_not_called()
            self.assertFalse(bridge._recovery.state.auto_recovering)

        # Enabling auto_relaunch (on strategy start) clears idle marker and starts watchdog
        with patch.object(bridge._watchdog, "start") as start_wd:
            bridge.set_auto_relaunch_enabled(True)
            start_wd.assert_called_once()
            self.assertTrue(bridge.auto_relaunch_enabled)
            self.assertEqual(bridge._recovery.state.last_action, "NONE")

        # Disabling auto_relaunch (on strategy stop) clears relaunch auto_recovering flag
        bridge._recovery.state.auto_recovering = True
        bridge.set_auto_relaunch_enabled(False)
        self.assertFalse(bridge.auto_relaunch_enabled)
        self.assertFalse(bridge._recovery.state.auto_recovering)

    def test_launch_and_login_exhausts_after_three_failures_for_workbench_lifetime(self) -> None:
        attempts = 0

        def _fail_launch(**_kwargs):
            nonlocal attempts
            attempts += 1
            raise BridgeError(f"launch fail #{attempts}", code="E_WH6_LAUNCH_TIMEOUT")

        bridge = WH6Bridge(
            pid=4242,
            recovery_config=RecoveryConfig(enabled=True, max_launch_failures=3, retry_cooldown_seconds=0.0),
            auto_start_watchdog=True,
            auto_relaunch_enabled=True,
        )
        with (
            patch("bridges.wh6.bridge.launch_and_login_wh6", side_effect=_fail_launch),
            patch.object(bridge._watchdog, "start") as start_wd,
        ):
            # Failures 1 & 2 raise original timeout error and schedule recovery
            for expected in (1, 2):
                with self.assertRaises(BridgeError) as ctx:
                    bridge.launch_and_login()
                self.assertEqual(ctx.exception.code, "E_WH6_LAUNCH_TIMEOUT")
                self.assertEqual(bridge._recovery.state.launch_failure_count, expected)
                self.assertFalse(bridge._recovery.state.launch_exhausted)
            self.assertEqual(start_wd.call_count, 2)

            # Failure 3 latches launch_exhausted and raises E_WH6_LAUNCH_EXHAUSTED
            with self.assertRaises(BridgeError) as ctx3:
                bridge.launch_and_login()
            self.assertEqual(ctx3.exception.code, "E_WH6_LAUNCH_EXHAUSTED")
            self.assertTrue(bridge._recovery.state.launch_exhausted)
            self.assertTrue(bridge._recovery.state.paused)
            self.assertTrue(bridge._recovery.state.requires_manual)
            self.assertFalse(bridge._recovery.state.auto_recovering)
            self.assertEqual(attempts, 3)

            # Subsequent call (even after toggling auto_relaunch off/on or reset_pause) does NOT retry
            bridge.set_auto_relaunch_enabled(False)
            bridge.set_auto_relaunch_enabled(True)
            bridge._recovery.reset_pause()
            with self.assertRaises(BridgeError) as ctx4:
                bridge.launch_and_login()
            self.assertEqual(ctx4.exception.code, "E_WH6_LAUNCH_EXHAUSTED")
            self.assertEqual(attempts, 3)
            self.assertEqual(start_wd.call_count, 2)

            status = bridge.get_watchdog_status()
            self.assertTrue(status["launch_exhausted"])
            self.assertEqual(status["launch_failure_count"], 3)
            self.assertEqual(status["max_launch_failures"], 3)

    def test_launch_and_login_clears_stale_prelaunch_unhealthy_state(self) -> None:
        from bridges.wh6.guard import WH6ProcessInfo

        bridge = WH6Bridge(
            recovery_config=RecoveryConfig(enabled=True, max_launch_failures=3, retry_cooldown_seconds=0.0),
            auto_start_watchdog=False,
            auto_relaunch_enabled=False,
        )
        bridge._recovery.state.healthy = False
        bridge._recovery.state.last_error = "未找到运行中的 mytrader_wh.exe 进程"
        bridge._recovery.state.last_action = "IDLE_WAIT_STRATEGY_START"
        bridge._recovery.state.launch_failure_count = 1
        fake_proc = WH6ProcessInfo(
            pid=9876,
            exe_path="D:/wh6模拟版/mytrader_wh.exe",
            main_hwnd=1234,
            wh6_version="6.8.964",
            masked_account="131*****959",
            caption="wh6 － Ver6.8.964 文华模拟 - 131*****959",
        )
        with patch("bridges.wh6.bridge.launch_and_login_wh6", return_value=fake_proc):
            st = bridge.launch_and_login()
        self.assertTrue(st.connected)
        self.assertTrue(st.ready)
        self.assertEqual(bridge._recovery.state.launch_failure_count, 0)
        self.assertIsNone(bridge._recovery.state.last_error)
        self.assertEqual(bridge._recovery.state.last_action, "LAUNCH_LOGIN_OK")
        self.assertNotIn("UNHEALTHY", st.message)


if __name__ == "__main__":
    unittest.main()
