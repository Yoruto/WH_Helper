"""Unit tests for RPA preflight guards, PopupGuard priority/dismiss failure, and TerminalPhase FSM."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import patch

from bridges.wh6.bridge import WH6Bridge
from bridges.wh6.guard import WH6ProcessInfo
from bridges.wh6.recovery import RecoveryConfig, TerminalPhase, WH6RecoveryManager
from bridges.wh6.ui_tree import DialogObservation, PopupCategory, PopupGuard, classify_popup, load_ui_map
from contracts import BridgeError

_BJ = timezone(timedelta(hours=8))


def _fake_proc(pid: int = 4242) -> WH6ProcessInfo:
    return WH6ProcessInfo(
        pid=pid,
        exe_path="C:\\wh6\\mytrader_wh.exe",
        main_hwnd=100,
        wh6_version="6.8.964",
        masked_account="151*****896",
        caption="wh6 文华模拟 - 151*****896",
    )


class TestWH6RpaFsmAndPreflight(unittest.TestCase):
    def test_safe_cancel_already_terminal_not_shadowed_by_broad_failure_keyword(self) -> None:
        ui_map = load_ui_map()
        benign_cancel = DialogObservation(
            hwnd=301,
            title="提示",
            class_name="#32770",
            body_texts=("撤单失败：该委托已全部成交，不能进行撤单操作",),
            buttons={"确定": 1},
        )
        dec = classify_popup(benign_cancel, ui_map.popup_rules)
        self.assertEqual(dec.category, PopupCategory.SAFE_DISMISS)
        self.assertEqual(dec.rule_name, "safe_cancel_already_terminal")
        self.assertEqual(dec.action, "DISMISS")

        # Real critical trading alert remains CRITICAL_ALERT
        real_risk = DialogObservation(
            hwnd=302,
            title="交易回报",
            class_name="#32770",
            body_texts=("下单失败：可用资金不足",),
            buttons={"确定": 1},
        )
        dec_risk = classify_popup(real_risk, ui_map.popup_rules)
        self.assertEqual(dec_risk.category, PopupCategory.CRITICAL_ALERT)
        self.assertEqual(dec_risk.action, "BLOCK_AND_ALERT")

    def test_failed_safe_dismiss_transitions_to_degraded_popup_not_healthy(self) -> None:
        tip = DialogObservation(
            hwnd=401,
            title="版本更新提示",
            class_name="#32770",
            body_texts=("发现最新版本", "今日不再弹出"),
            buttons={"关闭": 1},
        )
        mgr = WH6RecoveryManager(
            config=RecoveryConfig(enabled=True, non_trading_silent=False, retry_cooldown_seconds=1.0),
            verify_fn=lambda _pid: _fake_proc(),
            collect_dialogs_fn=lambda _pid: [tip],
            dismiss_fn=lambda _d, _b: False,
            now_fn=lambda: datetime(2026, 12, 27, 10, 0, tzinfo=_BJ),
        )
        res = mgr.recover_step()
        self.assertEqual(res, "RETRY_SCHEDULED")
        self.assertFalse(mgr.state.healthy)
        self.assertEqual(mgr.state.phase, TerminalPhase.DEGRADED_POPUP)
        self.assertEqual(mgr.state.last_action, "SAFE_DISMISS_FAILED")

    def test_auth_blocked_auto_recovers_when_only_safe_dismiss_popup_remains(self) -> None:
        dismissed: list[int] = []
        tip = DialogObservation(
            hwnd=501,
            title="免责声明及隐私政策",
            class_name="#32770",
            body_texts=(),
            buttons={"确定": 1},
        )
        mgr = WH6RecoveryManager(
            config=RecoveryConfig(enabled=True, non_trading_silent=False),
            verify_fn=lambda _pid: _fake_proc(),
            collect_dialogs_fn=lambda _pid: [] if dismissed else [tip],
            dismiss_fn=lambda d, _b: dismissed.append(d.hwnd) or True,
            now_fn=lambda: datetime(2026, 12, 27, 10, 0, tzinfo=_BJ),
        )
        mgr._pause("登录失败", manual=True, auth_blocked=True)
        self.assertTrue(mgr.state.auth_blocked)
        self.assertEqual(mgr.state.phase, TerminalPhase.AUTH_BLOCKED)

        res = mgr.recover_step()
        self.assertEqual(res, "HEALTHY")
        self.assertEqual(dismissed, [501])
        self.assertFalse(mgr.state.auth_blocked)
        self.assertFalse(mgr.state.paused)
        self.assertTrue(mgr.state.healthy)
        self.assertEqual(mgr.state.phase, TerminalPhase.READY)

    def test_manual_connect_and_launch_success_clear_launch_exhausted_and_auth_blocked(self) -> None:
        bridge = WH6Bridge(
            pid=4242,
            recovery_config=RecoveryConfig(enabled=True, max_launch_failures=1, retry_cooldown_seconds=0.0),
            auto_start_watchdog=False,
            auto_relaunch_enabled=True,
        )
        try:
            # 1) Launch exhaustion cleared when operator manually starts WH6 and connect() verifies it
            bridge._recovery.record_launch_failure(BridgeError("timeout", code="E_WH6_LAUNCH_TIMEOUT"))
            self.assertTrue(bridge._recovery.state.launch_exhausted)
            self.assertTrue(bridge._recovery.state.paused)
            self.assertEqual(bridge._recovery.state.phase, TerminalPhase.LAUNCH_EXHAUSTED)

            with patch("bridges.wh6.bridge.verify_simulation_process", return_value=_fake_proc()):
                st = bridge.connect()
            self.assertTrue(st.connected)
            self.assertTrue(st.ready)
            self.assertFalse(bridge._recovery.state.launch_exhausted)
            self.assertFalse(bridge._recovery.state.paused)
            self.assertEqual(bridge._recovery.state.phase, TerminalPhase.READY)

            # 2) auth_blocked cleared when subsequent launch_and_login succeeds
            bridge._recovery._pause("验证码", manual=True, auth_blocked=True)
            self.assertTrue(bridge._recovery.state.auth_blocked)
            with patch("bridges.wh6.bridge.launch_and_login_wh6", return_value=_fake_proc()):
                st2 = bridge.launch_and_login()
            self.assertTrue(st2.ready)
            self.assertFalse(bridge._recovery.state.auth_blocked)
            self.assertFalse(bridge._recovery.state.paused)
            self.assertEqual(bridge._recovery.state.phase, TerminalPhase.READY)
        finally:
            bridge.disconnect()

    def test_popup_guard_sweep_marks_dismissed_false_as_blocking(self) -> None:
        ui_map = load_ui_map()
        tip = DialogObservation(
            hwnd=601,
            title="版本更新提示",
            class_name="#32770",
            body_texts=("发现最新版本",),
            buttons={"关闭": 1},
        )
        guard = PopupGuard(ui_map, dismiss_fn=lambda _d, _b: False)
        decs = guard.sweep([tip])
        self.assertEqual(len(decs), 1)
        self.assertIs(decs[0].dismissed, False)
        self.assertIsNotNone(guard.has_blocking_alert(decs))


if __name__ == "__main__":
    unittest.main()
