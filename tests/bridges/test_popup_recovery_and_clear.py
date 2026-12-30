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

    def test_untitled_classic_order_panel_68977_filtered_while_confirms_preserved(self) -> None:
        from unittest.mock import patch

        from bridges.wh6.ui_tree.classifier import VisibleWindowSnapshot
        from bridges.wh6.ui_tree.win32_adapter import collect_dialogs, is_embedded_order_panel_popup

        # Exact button snapshot from WH6 6.8.977 AI_CODE_FIX_REPORT_20261230_130440_8ad45323da28.md
        classic_panel_buttons = {
            lbl: idx
            for idx, lbl in enumerate(
                [
                    "平33%",
                    "平50%",
                    "平100%",
                    "反手",
                    "期货",
                    "期权",
                    "行权弃权",
                    "损盈",
                    "价格  ...",
                    "5719.6",
                    "5718.8",
                    "先开先平",
                    "<= 5",
                    "撤单",
                    "对价跟",
                    "排队跟",
                    "连续追",
                    "自动开平",
                    "买卖",
                    "开平",
                    "...",
                    "下单（买 开仓）",
                    "保值",
                    "复位",
                    "添加",
                    "价格条件单",
                    "时间条件单",
                    "开盘触发条件单",
                    "附加条件  价格",
                ],
                start=1,
            )
        }
        self.assertTrue(is_embedded_order_panel_popup("", classic_panel_buttons))
        # Collapsed variant without condition-order buttons still matches.
        collapsed = {k: v for k, v in classic_panel_buttons.items() if "条件单" not in k}
        self.assertTrue(is_embedded_order_panel_popup("", collapsed))
        # Safety counter-examples: titled or modal-button dialogs MUST NEVER be filtered out.
        self.assertFalse(is_embedded_order_panel_popup("下单确认", classic_panel_buttons))
        self.assertFalse(is_embedded_order_panel_popup("", {**classic_panel_buttons, "确定": 99}))
        self.assertFalse(is_embedded_order_panel_popup("", {**classic_panel_buttons, "取消": 99}))
        self.assertFalse(is_embedded_order_panel_popup("", {"平33%": 1, "平50%": 2, "平100%": 3}))

        fake_wins = [
            VisibleWindowSnapshot(hwnd=330372, title="", class_name="#32770", is_foreground=True),
            VisibleWindowSnapshot(hwnd=330373, title="平仓确认", class_name="#32770", is_foreground=False),
        ]

        def _fake_contents(hwnd: int):
            if hwnd == 330372:
                return ("平33%", "平50%", "平100%", "反手", "期货", "期权", "行权弃权", "损盈"), classic_panel_buttons
            return ("确认平仓?",), {"确定": 1, "取消": 2}

        with (
            patch("bridges.wh6.ui_tree.win32_adapter.collect_visible_windows", return_value=fake_wins),
            patch("bridges.wh6.ui_tree.win32_adapter._read_dialog_contents", side_effect=_fake_contents),
            patch("bridges.wh6.ui_tree.win32_adapter.is_trading_login_dialog_hwnd", return_value=False),
        ):
            found = collect_dialogs(4604, load_ui_map())
        self.assertEqual([d.hwnd for d in found], [330373])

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

    def test_passive_auto_dismiss_handles_unknown_push_popups_safely(self) -> None:
        from bridges.wh6.ui_tree import PopupGuard

        ui_map = load_ui_map()
        dismissed: list[tuple[int, str | None]] = []
        guard = PopupGuard(ui_map, dismiss_fn=lambda d, b: dismissed.append((d.hwnd, b)) or True)

        # Unknown marketing/push dialog with zero title match, closed via passive button.
        push_dlg = DialogObservation(
            hwnd=9101,
            title="全新行情功能上线",
            class_name="#32770",
            body_texts=("体验新版K线主题",),
            buttons={"查看详情": 1, "我知道了": 2},
            is_modal_blocking=False,
        )
        decs = guard.sweep([push_dlg])
        self.assertEqual(decs[0].category, PopupCategory.SAFE_DISMISS)
        self.assertEqual(decs[0].rule_name, "auto_safe_passive_dismiss")
        self.assertEqual(dismissed, [(9101, "我知道了")])

        # Safety: dialogs with trading/risk/auth keywords are NOT auto-dismissed by the generic fallback.
        dismissed.clear()
        trading_dlg = DialogObservation(
            hwnd=9102,
            title="自定义窗口",
            class_name="#32770",
            body_texts=("平仓手数超限",),
            buttons={"关闭": 1},
            is_modal_blocking=False,
        )
        decs_tr = guard.sweep([trading_dlg])
        self.assertEqual(decs_tr[0].category, PopupCategory.UNKNOWN)
        self.assertEqual(dismissed, [])

        # Safety: confirm-only ('确定') unknown dialog is NOT auto-clicked (left for DeepSeek/operator).
        ok_only = DialogObservation(
            hwnd=9103,
            title="未知弹窗",
            class_name="#32770",
            body_texts=("请确认环境信息",),
            buttons={"确定": 1},
            is_modal_blocking=True,
        )
        decs_ok = guard.sweep([ok_only])
        self.assertEqual(decs_ok[0].category, PopupCategory.UNKNOWN)
        self.assertEqual(dismissed, [])

    def test_real_win32_modality_and_execution_blocker_policy(self) -> None:
        from unittest.mock import patch

        from bridges.wh6.ui_tree import PopupGuard
        from bridges.wh6.ui_tree.classifier import VisibleWindowSnapshot
        from bridges.wh6.ui_tree.win32_adapter import _is_dialog_modal_blocking

        ui_map = load_ui_map()
        dlg_win = VisibleWindowSnapshot(hwnd=500, title="", class_name="#32770", is_foreground=True)

        # Both MAIN_WINDOW and ACCOUNT_WINDOW enabled -> NOT modal blocking.
        enabled_wins = [
            VisibleWindowSnapshot(hwnd=1, title="WH6 模拟", class_name="Afx:Main", is_enabled=True),
            VisibleWindowSnapshot(hwnd=2, title="模拟账户", class_name="#32770", is_enabled=True),
            dlg_win,
        ]
        with patch("bridges.wh6.ui_tree.win32_adapter.win32gui.GetWindow", return_value=0):
            self.assertFalse(_is_dialog_modal_blocking(dlg_win, enabled_wins, ui_map))

        # ACCOUNT_WINDOW disabled by Win32 modal -> IS modal blocking.
        disabled_acct_wins = [
            VisibleWindowSnapshot(hwnd=1, title="WH6 模拟", class_name="Afx:Main", is_enabled=True),
            VisibleWindowSnapshot(hwnd=2, title="模拟账户", class_name="#32770", is_enabled=False),
            dlg_win,
        ]
        with patch("bridges.wh6.ui_tree.win32_adapter.win32gui.GetWindow", return_value=0):
            self.assertTrue(_is_dialog_modal_blocking(dlg_win, disabled_acct_wins, ui_map))

        # Execution blocker policy: non-modal UNKNOWN never blocks execution;
        # modal UNKNOWN, CRITICAL_ALERT, and unexpected EXPECTED_CONFIRM always block.
        guard = PopupGuard(ui_map, dismiss_fn=lambda _d, _b: False)
        non_modal_unknown = DialogObservation(
            hwnd=501,
            title="",
            class_name="#32770",
            body_texts=("未来新版本面板 平仓 反手",),
            buttons={"查看": 1},
            is_modal_blocking=False,
        )
        self.assertIsNone(guard.has_execution_blocker([non_modal_unknown], guard.sweep([non_modal_unknown])))

        modal_unknown = DialogObservation(
            hwnd=502,
            title="强制升级提示",
            class_name="#32770",
            body_texts=("需要重启软件",),
            buttons={"确定": 1},
            is_modal_blocking=True,
        )
        self.assertIsNotNone(guard.has_execution_blocker([modal_unknown], guard.sweep([modal_unknown])))

        non_modal_critical = DialogObservation(
            hwnd=503,
            title="交易回报",
            class_name="#32770",
            body_texts=("可用资金不足",),
            buttons={"确定": 1},
            is_modal_blocking=False,
        )
        self.assertIsNotNone(guard.has_execution_blocker([non_modal_critical], guard.sweep([non_modal_critical])))

        non_modal_confirm = DialogObservation(
            hwnd=504,
            title="下单确认",
            class_name="#32770",
            body_texts=("买入1手?",),
            buttons={"确定": 1, "取消": 2},
            is_modal_blocking=False,
        )
        self.assertIsNotNone(
            guard.has_execution_blocker(
                [non_modal_confirm],
                guard.sweep([non_modal_confirm], allow_expected_confirm=False),
            )
        )

    def test_executor_prepare_ignores_non_modal_unknown_panel_so_close_proceeds(self) -> None:
        from unittest.mock import MagicMock, patch

        from bridges.wh6.executor import WH6Executor

        executor = WH6Executor(pid=4604)
        fake_proc = MagicMock(pid=4604, main_hwnd=1, masked_account="151*****896")
        fake_snap = MagicMock(positions=[])
        non_modal_future_panel = DialogObservation(
            hwnd=666666,
            title="",
            class_name="#32770",
            body_texts=("未来某未知交易面板 下单 平仓 反手",),
            buttons={"自定义按钮A": 1},
            is_modal_blocking=False,
        )
        with (
            patch("bridges.wh6.executor.verify_simulation_process", return_value=fake_proc),
            patch("bridges.wh6.executor.collect_dialogs", return_value=[non_modal_future_panel]),
            patch("bridges.wh6.executor.ensure_account_window", return_value=2222),
            patch("bridges.wh6.executor.restore_and_focus"),
            patch("bridges.wh6.executor.ensure_english_ime"),
            patch("bridges.wh6.executor.read_account_snapshot", return_value=fake_snap),
        ):
            pid, acct_hwnd, snap = executor._prepare()
        self.assertEqual((pid, acct_hwnd, snap), (4604, 2222, fake_snap))

    def test_dismiss_non_trading_dialog_safe_calls_real_recovery_dismiss(self) -> None:
        import threading

        from bridges.wh6.bridge import WH6Bridge
        from bridges.wh6.rpa_actor import WH6UiActor

        live_dialogs: list[DialogObservation] = [
            DialogObservation(
                hwnd=8888,
                title="关于",
                class_name="#32770",
                body_texts=("wh6期货行情交易软件", "版本号 6.8.977"),
                buttons={"确认": 1, "账号信息": 2},
                is_modal_blocking=True,
            )
        ]
        dismissed_calls: list[tuple[int, str | None]] = []

        def _fake_dismiss(dlg: DialogObservation, btn: str | None) -> bool:
            dismissed_calls.append((dlg.hwnd, btn))
            live_dialogs.clear()
            return True

        recovery = WH6RecoveryManager(
            ui_map=load_ui_map(),
            verify_fn=lambda _pid: _FakeProc(),
            collect_dialogs_fn=lambda _pid: list(live_dialogs),
            dismiss_fn=_fake_dismiss,
        )
        recovery.pid = 1234
        recovery.state.transition(
            TerminalPhase.DEGRADED_POPUP,
            action="UNKNOWN_POPUP_OBSERVED",
            error="关于弹窗",
        )

        class _FakeWatchdog:
            def mark_operation_start(self, _cat: str = "") -> None:
                pass

            def mark_operation_end(self) -> None:
                pass

        bridge = WH6Bridge.__new__(WH6Bridge)
        bridge.pid = 1234
        bridge._lock_wait_timeout = 2.0
        bridge._watchdog = _FakeWatchdog()
        bridge._recovery = recovery
        bridge._actor = WH6UiActor(ui_lock=threading.Lock(), thread_name="test-dismiss-real-rec")
        try:
            res = bridge.dismiss_non_trading_dialog_safe(8888, method="click_button", button_text="确认")
            self.assertTrue(res["ok"], res)
            self.assertTrue(res["dismissed"])
            self.assertEqual(res["code"], "OK")
            self.assertEqual(dismissed_calls, [(8888, "确认")])
            self.assertEqual(recovery.state.phase, TerminalPhase.READY)
        finally:
            bridge._actor.stop(timeout=1.0)


if __name__ == "__main__":
    unittest.main()
