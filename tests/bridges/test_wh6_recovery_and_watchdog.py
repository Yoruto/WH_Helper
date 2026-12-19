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


if __name__ == "__main__":
    unittest.main()
