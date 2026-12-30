"""Offline tests for WH6 UI Space Tree, ScreenClassifier, PopupGuard, and UIRouter."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from bridges.wh6.ui_tree import (
    DialogObservation,
    PopupCategory,
    PopupGuard,
    ScreenClassifier,
    UIRouter,
    UITransition,
    VisibleWindowSnapshot,
    load_ui_map,
)
from contracts import BridgeError


class WH6UITreeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ui_map = load_ui_map()

    def test_ui_map_controls_and_bfs_routes(self) -> None:
        self.assertEqual(self.ui_map.version, "6.8.964")
        ctrl = self.ui_map.get_control("ACCOUNT_WINDOW", "contract_edit")
        self.assertIsNotNone(ctrl)
        assert ctrl is not None
        self.assertEqual(ctrl.automation_id, "1974")

        router = UIRouter(self.ui_map)
        path = router.plan_path("ORDER_SMALL_WINDOW", "ACCOUNT_WINDOW:TAB_POSITIONS")
        self.assertEqual(
            [(t.source, t.target) for t in path],
            [
                ("ORDER_SMALL_WINDOW", "MAIN_WINDOW"),
                ("MAIN_WINDOW", "ACCOUNT_WINDOW"),
                ("ACCOUNT_WINDOW", "ACCOUNT_WINDOW:TAB_POSITIONS"),
            ],
        )

        tab_switch = router.plan_path("ACCOUNT_WINDOW:TAB_TRADES", "ACCOUNT_WINDOW:TAB_POSITIONS")
        self.assertEqual(len(tab_switch), 1)
        self.assertEqual(tab_switch[0].action, "持仓")

    def test_screen_classifier(self) -> None:
        classifier = ScreenClassifier(self.ui_map)
        main_win = VisibleWindowSnapshot(
            hwnd=1,
            title="文华财经 WH6 模拟",
            class_name="Afx:Main",
            is_foreground=False,
        )
        acct_pos = VisibleWindowSnapshot(
            hwnd=2,
            title="模拟账户 - 151*****896",
            class_name="#32770",
            is_foreground=True,
            visible_control_ids=frozenset({"2410", "2411"}),
        )
        self.assertEqual(classifier.classify([main_win, acct_pos]), "ACCOUNT_WINDOW:TAB_POSITIONS")

        small_ord = VisibleWindowSnapshot(
            hwnd=3,
            title="下单小窗口",
            class_name="#32770",
            is_foreground=True,
        )
        self.assertEqual(classifier.classify([main_win, small_ord]), "ORDER_SMALL_WINDOW")

    def test_popup_guard_three_categories(self) -> None:
        dismissed: list[tuple[int, str | None]] = []
        guard = PopupGuard(
            self.ui_map,
            dismiss_fn=lambda dlg, btn: dismissed.append((dlg.hwnd, btn)) is None,
        )

        tip = DialogObservation(
            hwnd=10,
            title="版本更新提示",
            class_name="#32770",
            body_texts=("发现最新版本", "今日不再弹出"),
            buttons={"关闭": 100, "确定": 101},
        )
        confirm = DialogObservation(
            hwnd=11,
            title="操作确认",
            class_name="#32770",
            body_texts=("买入开仓 IF2612 1手",),
            buttons={"确定": 1, "取消": 2},
        )
        alert = DialogObservation(
            hwnd=12,
            title="交易回报",
            class_name="#32770",
            body_texts=("撤单失败 原因:可用资金不足",),
            buttons={"确定": 1},
            is_modal_blocking=True,
        )

        decs = guard.sweep([tip, confirm], allow_expected_confirm=True)
        self.assertEqual(decs[0].category, PopupCategory.SAFE_DISMISS)
        self.assertEqual(dismissed, [(10, "关闭")])
        self.assertEqual(decs[1].category, PopupCategory.EXPECTED_CONFIRM)
        self.assertIsNone(guard.has_blocking_alert(decs))

        decs_alert = guard.sweep([alert])
        self.assertEqual(decs_alert[0].category, PopupCategory.CRITICAL_ALERT)
        self.assertIsNotNone(guard.has_blocking_alert(decs_alert))

        # WH6 "通知" popup (e.g. broker/system notice with 上一条/下一条/关闭/确认) is safely dismissed via 关闭,
        # while a "通知" popup containing critical risk keywords still triggers CRITICAL_ALERT.
        dismissed.clear()
        notice = DialogObservation(
            hwnd=13,
            title="通知",
            class_name="#32770",
            body_texts=("期货公司日常提示",),
            buttons={"上一条": 201, "下一条": 202, "关闭": 203, "确认": 204},
        )
        decs_notice = guard.sweep([notice])
        self.assertEqual(decs_notice[0].category, PopupCategory.SAFE_DISMISS)
        self.assertEqual(dismissed, [(13, "关闭")])

        risk_notice = DialogObservation(
            hwnd=14,
            title="通知",
            class_name="#32770",
            body_texts=("您的账户保证金不足，存在强平风险",),
            buttons={"关闭": 205, "确认": 206},
        )
        decs_risk = guard.sweep([risk_notice])
        self.assertEqual(decs_risk[0].category, PopupCategory.CRITICAL_ALERT)
        self.assertIsNotNone(guard.has_blocking_alert(decs_risk))

    def test_router_navigate_to_with_simulated_transitions_and_alert_block(self) -> None:
        state = {"screen": "ORDER_SMALL_WINDOW", "dialogs": []}
        executed: list[UITransition] = []

        def observe_windows() -> list[VisibleWindowSnapshot]:
            s = state["screen"]
            if s == "ORDER_SMALL_WINDOW":
                return [VisibleWindowSnapshot(hwnd=3, title="下单小窗口", class_name="#32770", is_foreground=True)]
            if s == "MAIN_WINDOW":
                return [VisibleWindowSnapshot(hwnd=1, title="WH6 模拟", class_name="Afx:Main", is_foreground=True)]
            if s == "ACCOUNT_WINDOW":
                return [VisibleWindowSnapshot(hwnd=2, title="模拟账户", class_name="#32770", is_foreground=True)]
            return [
                VisibleWindowSnapshot(
                    hwnd=2,
                    title="模拟账户",
                    class_name="#32770",
                    is_foreground=True,
                    visible_control_ids=frozenset({"2410"}),
                )
            ]

        def execute_transition(tr: UITransition) -> None:
            executed.append(tr)
            state["screen"] = tr.target

        router = UIRouter(self.ui_map)
        landed = router.navigate_to(
            "ACCOUNT_WINDOW:TAB_POSITIONS",
            observe_windows=observe_windows,
            observe_dialogs=lambda: state["dialogs"],
            execute_transition=execute_transition,
        )
        self.assertEqual(landed, "ACCOUNT_WINDOW:TAB_POSITIONS")
        self.assertEqual(len(executed), 3)

        # Critical alert blocks navigation
        state["dialogs"] = [
            DialogObservation(
                hwnd=99,
                title="交易回报",
                class_name="#32770",
                body_texts=("连接断开",),
            )
        ]
        with self.assertRaises(BridgeError) as ctx:
            router.navigate_to(
                "MAIN_WINDOW",
                observe_windows=observe_windows,
                observe_dialogs=lambda: state["dialogs"],
                execute_transition=execute_transition,
            )
        self.assertEqual(ctx.exception.code, "E_UI_BLOCKING_POPUP")

    def test_menu_command_fallbacks_and_non_routable_order_small_window(self) -> None:
        from unittest.mock import patch

        from bridges.wh6.ui_tree import TransitionAction, win32_adapter

        by_edge = {(t.source, t.target): t for t in self.ui_map.transitions}
        self.assertIn("LOGIN_DIALOG", self.ui_map.nodes)
        login_tr = by_edge[("MAIN_WINDOW", "LOGIN_DIALOG")]
        self.assertEqual(
            login_tr.actions,
            (
                TransitionAction("menu_command", "账户>登录交易账户"),
                TransitionAction("hotkey", "CTRL+~"),
            ),
        )
        acct_tr = by_edge[("MAIN_WINDOW", "ACCOUNT_WINDOW")]
        self.assertEqual(
            acct_tr.actions,
            (
                TransitionAction("menu_command", "账户>期货账户>账户大窗口"),
                TransitionAction("hotkey", "CTRL+~"),
            ),
        )
        large_tr = by_edge[("MAIN_WINDOW", "ORDER_LARGE_WINDOW")]
        self.assertEqual(
            large_tr.actions,
            (
                TransitionAction("menu_command", "账户>期货账户>下单大窗口"),
                TransitionAction("hotkey", "SPACE"),
            ),
        )

        # ORDER_SMALL_WINDOW must NOT be auto-routable from MAIN_WINDOW via BFS.
        small_tr = by_edge[("MAIN_WINDOW", "ORDER_SMALL_WINDOW")]
        self.assertFalse(small_tr.auto_routable)
        router = UIRouter(self.ui_map)
        with self.assertRaises(BridgeError) as ctx:
            router.plan_path("MAIN_WINDOW", "ORDER_SMALL_WINDOW")
        self.assertEqual(ctx.exception.code, "E_UI_NO_PATH")

        # execute_ui_transition uses menu_command first and skips hotkey when menu succeeds.
        main_win = VisibleWindowSnapshot(hwnd=1, title="WH6 模拟", class_name="Afx:Main", is_foreground=True)
        hotkeys: list[str] = []
        menus: list[str] = []
        with (
            patch.object(win32_adapter, "collect_visible_windows", return_value=[main_win]),
            patch.object(win32_adapter, "restore_and_focus"),
            patch.object(
                win32_adapter,
                "invoke_menu_command",
                side_effect=lambda _h, path: menus.append(path) or True,
            ),
            patch.object(win32_adapter, "_send_hotkey", side_effect=lambda a: hotkeys.append(a)),
            patch.object(win32_adapter.time, "sleep"),
        ):
            win32_adapter.execute_ui_transition(4242, self.ui_map, acct_tr, main_hwnd=1)
        self.assertEqual(menus, ["账户>期货账户>账户大窗口"])
        self.assertEqual(hotkeys, [])

        # When menu_command returns False, execute_ui_transition automatically falls back to hotkey.
        menus.clear()
        with (
            patch.object(win32_adapter, "collect_visible_windows", return_value=[main_win]),
            patch.object(win32_adapter, "restore_and_focus"),
            patch.object(
                win32_adapter,
                "invoke_menu_command",
                side_effect=lambda _h, path: menus.append(path) or False,
            ),
            patch.object(win32_adapter, "_send_hotkey", side_effect=lambda a: hotkeys.append(a)),
            patch.object(win32_adapter.time, "sleep"),
        ):
            win32_adapter.execute_ui_transition(4242, self.ui_map, acct_tr, main_hwnd=1)
        self.assertEqual(menus, ["账户>期货账户>账户大窗口"])
        self.assertEqual(hotkeys, ["CTRL+~"])

    def test_ensure_account_window_prefers_menu_command_over_ctrl_tilde(self) -> None:
        from unittest.mock import patch

        from bridges.wh6 import window as wh6_win
        from bridges.wh6.guard import WH6ProcessInfo

        info = WH6ProcessInfo(
            pid=5001,
            exe_path="D:\\wh6\\mytrader_wh.exe",
            main_hwnd=1001,
            wh6_version="6.8.977",
            masked_account="131*****959",
            caption="WH6模拟 131*****959",
        )
        opened = [False]
        clock = [100.0]
        hotkeys: list[int] = []
        menu_calls: list[int] = []

        def _fake_menu(h: int) -> bool:
            menu_calls.append(h)
            opened[0] = True
            return True

        with (
            patch.object(wh6_win, "verify_simulation_process", return_value=info),
            patch.object(wh6_win, "find_account_window", side_effect=lambda _pid: 7777 if opened[0] else None),
            patch.object(wh6_win, "close_order_small_windows", return_value=0),
            patch.object(wh6_win, "restore_and_focus"),
            patch.object(wh6_win, "_open_account_window_via_menu", side_effect=_fake_menu),
            patch.object(wh6_win, "_send_ctrl_tilde", side_effect=lambda: hotkeys.append(1)),
            patch.object(wh6_win.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(wh6_win.time, "sleep", side_effect=lambda s: clock.__setitem__(0, clock[0] + s)),
        ):
            hwnd = wh6_win.ensure_account_window(5001, open_if_missing=True, timeout=4.0)
        self.assertEqual(hwnd, 7777)
        self.assertEqual(menu_calls, [1001])
        self.assertEqual(hotkeys, [])


if __name__ == "__main__":
    unittest.main()
