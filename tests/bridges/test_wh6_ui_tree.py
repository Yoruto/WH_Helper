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


if __name__ == "__main__":
    unittest.main()
