"""Regression tests for DEGRADED_POPUP phase transition, zombie banner clearing, and 网络状况报告 rule."""

from __future__ import annotations

from dataclasses import dataclass
import unittest

from bridges.wh6.recovery import RecoveryConfig, TerminalPhase, WH6RecoveryManager
from bridges.wh6.ui_tree import DialogObservation, PopupCategory, classify_popup, load_ui_map
from bridges.wh6.watchdog import WH6Watchdog


@dataclass(frozen=True)
class _FakeProc:
    pid: int = 1234
    main_hwnd: int = 5678
    masked_account: str = "13***0959"


class PopupRecoveryAndClearRegressionTests(unittest.TestCase):
    def test_network_status_report_matches_safe_dismiss_wm_close(self) -> None:
        ui_map = load_ui_map()
        dlg = DialogObservation(
            hwnd=8801,
            title="网络状况报告",
            class_name="#32770",
            body_texts=(
                "最近7日软件累计运行1186分钟",
                "发生行情断线320次",
                "发生网络丢包2次",
                "结论：您的网络状况不佳，会导致行情卡、慢等问题",
            ),
            buttons={"查看详情": 1001, "一天只提示一次": 1002},
            is_modal_blocking=True,
        )
        dec = classify_popup(dlg, ui_map.popup_rules)
        self.assertEqual(dec.category, PopupCategory.SAFE_DISMISS)
        self.assertEqual(dec.rule_name, "safe_network_status_report")
        self.assertEqual(dec.action, "DISMISS")
        self.assertIsNone(dec.dismiss_button)

    def test_unknown_popup_sets_degraded_popup_and_clears_after_manual_close_even_if_auto_recovering_cleared(
        self,
    ) -> None:
        live_dialogs: list[DialogObservation] = [
            DialogObservation(
                hwnd=9901,
                title="某个全新的未知提示窗",
                class_name="#32770",
                body_texts=("这是一条尚未收录规则的新提示",),
                buttons={"查看详情": 1},
                is_modal_blocking=True,
            )
        ]

        recovery = WH6RecoveryManager(
            ui_map=load_ui_map(),
            config=RecoveryConfig(enabled=True, check_interval_seconds=0.1, non_trading_silent=False),
            verify_fn=lambda pid: _FakeProc(),
            collect_dialogs_fn=lambda pid: list(live_dialogs),
            dismiss_fn=lambda dlg, btn: True,
            verify_account_fn=lambda pid: True,
        )
        recovery.pid = 1234

        wd = WH6Watchdog(
            recovery=recovery,
            run_serialized=lambda fn, timeout=None: fn(),
            verify_fn=lambda pid: _FakeProc(),
            collect_dialogs_fn=lambda pid: list(live_dialogs),
        )

        # 1) Observing unknown popup MUST transition phase to DEGRADED_POPUP (wakes AI immediately)
        res1 = wd.probe_once()
        self.assertEqual(res1, "UNKNOWN_POPUP")
        self.assertEqual(recovery.state.phase, TerminalPhase.DEGRADED_POPUP)
        self.assertEqual(recovery.state.last_action, "UNKNOWN_POPUP_OBSERVED")
        self.assertFalse(recovery.state.healthy)

        # 2) Simulate what used to cause the zombie banner: auto_recovering somehow flipped to False
        #    and user manually closed the popup (live_dialogs becomes empty).
        recovery.state.auto_recovering = False
        live_dialogs.clear()

        res2 = wd.probe_once()
        self.assertIn(res2, {"HEALTHY", "SNAPSHOT_RECOVERED"})
        self.assertEqual(recovery.state.phase, TerminalPhase.READY)
        self.assertTrue(recovery.state.healthy)
        self.assertNotEqual(recovery.state.last_action, "UNKNOWN_POPUP_OBSERVED")
        self.assertIsNone(recovery.state.last_error)

    def test_order_confirm_not_swallowed_as_order_small_window(self) -> None:
        from bridges.wh6.ui_tree.classifier import VisibleWindowSnapshot
        from bridges.wh6.ui_tree.win32_adapter import _is_known_screen_window

        ui_map = load_ui_map()
        small_win = VisibleWindowSnapshot(hwnd=1, title="下单小窗口", class_name="#32770", is_foreground=True)
        confirm_win = VisibleWindowSnapshot(hwnd=2, title="下单确认", class_name="#32770", is_foreground=True)

        self.assertTrue(_is_known_screen_window(small_win, ui_map))
        self.assertFalse(_is_known_screen_window(confirm_win, ui_map))

    def test_watchdog_detects_stray_order_small_window_and_closes_serially(self) -> None:
        stray_hwnds = [7701]
        events: list[str] = []
        account_hwnd = [None]

        def _fake_find_stray(pid: int) -> list[int]:
            return list(stray_hwnds)

        def _fake_close_stray(pid: int) -> int:
            events.append(f"close_stray:{pid}")
            count = len(stray_hwnds)
            stray_hwnds.clear()
            return count

        def _fake_find_account(pid: int) -> int | None:
            return account_hwnd[0]

        def _fake_ensure_account(pid: int, *, open_if_missing: bool = False) -> int:
            events.append(f"ensure_account:{pid}:{open_if_missing}")
            account_hwnd[0] = 2002
            return 2002

        recovery = WH6RecoveryManager(
            ui_map=load_ui_map(),
            config=RecoveryConfig(enabled=True, check_interval_seconds=0.1, non_trading_silent=False),
            verify_fn=lambda pid: _FakeProc(),
            collect_dialogs_fn=lambda pid: [],
            dismiss_fn=lambda dlg, btn: True,
            find_account_fn=_fake_find_account,
            ensure_account_fn=_fake_ensure_account,
            find_stray_order_windows_fn=_fake_find_stray,
            close_stray_order_windows_fn=_fake_close_stray,
            verify_account_fn=lambda pid: True,
        )
        recovery.pid = 1234
        # Simulate stale banner left behind while stray 下单小窗口 stayed open
        recovery.state.transition(
            TerminalPhase.DEGRADED_POPUP,
            action="UNKNOWN_POPUP_OBSERVED",
            error="未知弹窗阻塞: 测试残留",
        )

        serialized_calls: list[str] = []

        def _run_serialized(fn, timeout=None):
            serialized_calls.append("serialized")
            return fn()

        wd = WH6Watchdog(
            recovery=recovery,
            run_serialized=_run_serialized,
            verify_fn=lambda pid: _FakeProc(),
            collect_dialogs_fn=lambda pid: [],
        )

        res = wd.probe_once()
        # Must execute inside _run_serialized (never mutating UI directly on watchdog thread)
        self.assertEqual(serialized_calls, ["serialized"])
        self.assertEqual(events, ["close_stray:1234", "ensure_account:1234:True"])
        self.assertEqual(stray_hwnds, [])
        self.assertEqual(account_hwnd[0], 2002)
        self.assertEqual(recovery.state.phase, TerminalPhase.READY)
        self.assertTrue(recovery.state.healthy)
        self.assertNotEqual(recovery.state.last_action, "UNKNOWN_POPUP_OBSERVED")
        self.assertIsNone(recovery.state.last_error)
        self.assertIn(res, {"HEALTHY", "SNAPSHOT_RECOVERED"})

    def test_untitled_embedded_order_panel_filtered_while_confirms_preserved(self) -> None:
        from unittest.mock import patch

        from bridges.wh6.ui_tree.classifier import VisibleWindowSnapshot
        from bridges.wh6.ui_tree.win32_adapter import collect_dialogs, is_embedded_order_panel_popup

        live_panel_buttons = {
            lbl: idx
            for idx, lbl in enumerate(
                [
                    "价格  ...",
                    "买入",
                    "卖出",
                    "平仓",
                    "反手",
                    "添加条件单",
                    "撤单",
                    "对价跟",
                    "排队跟",
                    "连续追",
                    "FAK",
                    "FOK",
                ],
                start=1,
            )
        }
        self.assertTrue(is_embedded_order_panel_popup("", live_panel_buttons))
        # Safety counter-examples: real confirmation dialogs MUST NEVER be filtered out.
        self.assertFalse(is_embedded_order_panel_popup("下单确认", live_panel_buttons))
        self.assertFalse(is_embedded_order_panel_popup("", {"确定": 1, "取消": 2}))
        self.assertFalse(is_embedded_order_panel_popup("", {"买入": 1, "取消": 2}))
        self.assertFalse(is_embedded_order_panel_popup("操作确认", {"确定": 1, "取消": 2}))

        fake_wins = [
            VisibleWindowSnapshot(hwnd=395592, title="", class_name="#32770", is_foreground=True),
            VisibleWindowSnapshot(hwnd=395593, title="操作确认", class_name="#32770", is_foreground=False),
        ]

        def _fake_contents(hwnd: int):
            if hwnd == 395592:
                return ("List1", "手数", "Spin1", "价格  ..."), live_panel_buttons
            return ("确认买入1手?",), {"确定": 1, "取消": 2}

        with (
            patch("bridges.wh6.ui_tree.win32_adapter.collect_visible_windows", return_value=fake_wins),
            patch("bridges.wh6.ui_tree.win32_adapter._read_dialog_contents", side_effect=_fake_contents),
            patch("bridges.wh6.ui_tree.win32_adapter.is_trading_login_dialog_hwnd", return_value=False),
        ):
            found = collect_dialogs(1234, load_ui_map())
        self.assertEqual([d.hwnd for d in found], [395593])

    def test_stale_degraded_popup_cleared_when_wh6_exits_or_non_trading_silent(self) -> None:
        from datetime import datetime, timedelta, timezone

        from bridges.wh6.guard import WH6SafetyError

        bj = timezone(timedelta(hours=8))

        # Case 1: auto_relaunch_enabled=False and process exited
        recovery = WH6RecoveryManager(
            ui_map=load_ui_map(),
            config=RecoveryConfig(enabled=True, check_interval_seconds=0.1, non_trading_silent=False),
            verify_fn=lambda _pid: (_ for _ in ()).throw(WH6SafetyError("no process")),
            auto_relaunch_enabled=False,
        )
        recovery.state.transition(
            TerminalPhase.DEGRADED_POPUP,
            action="UNKNOWN_POPUP_OBSERVED",
            error="未知弹窗阻塞: 旧句柄",
        )
        wd = WH6Watchdog(
            recovery=recovery,
            run_serialized=lambda fn, timeout=None: fn(),
            verify_fn=lambda _pid: (_ for _ in ()).throw(WH6SafetyError("no process")),
        )
        self.assertEqual(wd.probe_once(), "IDLE_WAIT_STRATEGY_START")
        self.assertEqual(recovery.state.phase, TerminalPhase.IDLE_WAIT_START)
        self.assertEqual(recovery.state.last_action, "IDLE_WAIT_STRATEGY_START")

        recovery.state.transition(
            TerminalPhase.DEGRADED_POPUP,
            action="UNKNOWN_POPUP_OBSERVED",
            error="未知弹窗阻塞: 旧句柄",
        )
        self.assertEqual(recovery.recover_step(), "IDLE_WAIT_STRATEGY_START")
        self.assertEqual(recovery.state.phase, TerminalPhase.IDLE_WAIT_START)

        # Case 2: non-trading silent window and process exited
        non_trading_dt = datetime(2026, 12, 30, 16, 0, 0, tzinfo=bj)
        recovery_nt = WH6RecoveryManager(
            ui_map=load_ui_map(),
            config=RecoveryConfig(enabled=True, check_interval_seconds=0.1, non_trading_silent=True),
            verify_fn=lambda _pid: (_ for _ in ()).throw(WH6SafetyError("no process")),
            now_fn=lambda: non_trading_dt,
            auto_relaunch_enabled=True,
        )
        recovery_nt.state.transition(
            TerminalPhase.DEGRADED_POPUP,
            action="UNKNOWN_POPUP_OBSERVED",
            error="未知弹窗阻塞: 旧句柄",
        )
        wd_nt = WH6Watchdog(
            recovery=recovery_nt,
            run_serialized=lambda fn, timeout=None: fn(),
            verify_fn=lambda _pid: (_ for _ in ()).throw(WH6SafetyError("no process")),
        )
        self.assertEqual(wd_nt.probe_once(), "IDLE_NON_TRADING")
        self.assertEqual(recovery_nt.state.phase, TerminalPhase.DISCONNECTED)
        self.assertEqual(recovery_nt.state.last_action, "IDLE_NON_TRADING")


if __name__ == "__main__":
    unittest.main()
