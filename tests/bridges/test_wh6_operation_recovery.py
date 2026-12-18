"""Bridge operation recovery fault-injection matrix (R01-R16, V01-FIX-04)."""

from __future__ import annotations

from contextlib import ExitStack
from decimal import Decimal
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from bridges.wh6 import RecoveryConfig, WH6Bridge
from bridges.wh6.executor import (
    OperationStep,
    OrderIntent as WH6OrderIntent,
    RecoveryAction,
    WH6Executor,
    _send_text,
    _set_via_clipboard,
    parse_confirm_dialog_fields,
    verify_cancel_confirm_dialog,
    verify_confirm_dialog,
)
from bridges.wh6.guard import WH6ProcessInfo, WH6SafetyError
from bridges.wh6.reader import AccountSnapshot as WH6RawSnapshot
from bridges.wh6.ui_tree import DialogObservation
from contracts import OrderIntent, OrderStatus


def _fake_proc(pid: int = 5001, masked_account: str = "1234****78") -> WH6ProcessInfo:
    return WH6ProcessInfo(
        pid=pid,
        exe_path=r"D:\wh6模拟版\mytrader_wh.exe",
        main_hwnd=1000 + pid,
        wh6_version="6.8.964",
        masked_account=masked_account,
        caption=f"文华财经wh6(模拟版) {masked_account}",
    )


class _FakeWH6UI:
    """Lightweight mutable UI state for deterministic WH6Executor fault injection."""

    def __init__(
        self,
        *,
        pid: int = 5001,
        hwnd: int = 2000,
        contract_edit: str = "IF2701",
        panel_contract: str = "IF2701",
        lots_edit: str = "1",
        price_edit: str = "3520.0",
        positions: list[dict[str, str]] | None = None,
        orders: list[dict[str, str]] | None = None,
    ) -> None:
        self.pid = pid
        self.hwnd = hwnd
        self.window_usable = True
        self.foreground_pid = pid
        self.contract_edit = contract_edit
        self.panel_contract = panel_contract
        self.lots_edit = lots_edit
        self.price_edit = price_edit
        self.positions: list[dict[str, str]] = list(positions or [])
        self.orders: list[dict[str, str]] = list(orders or [])
        self.dialogs: list[DialogObservation] = []
        self.confirm_texts_queue: list[tuple[list[str], dict[str, int]]] = []
        self.confirm_dialog_visible = True
        self.on_trade_click = None
        self.on_confirm_click = None
        self.on_select_pos_row = None
        self.orders_readable = True

        # Counters
        self.prepare_calls = 0
        self.set_contract_calls = 0
        self.set_lots_calls = 0
        self.set_price_calls = 0
        self.trade_btn_clicks = 0
        self.confirm_clicks = 0
        self.cancel_clicks = 0
        self.dismissed_popups: list[tuple[int, str | None]] = []

    def make_snap(self) -> WH6RawSnapshot:
        return WH6RawSnapshot(
            captured_at="2026-12-18T10:00:00+08:00",
            process=_fake_proc(self.pid),
            account_hwnd=self.hwnd,
            account_window_minimized=not self.window_usable,
            current_contract=self.panel_contract,
            funds={"equity": Decimal("1000000"), "available": Decimal("850000"), "risk_ratio": Decimal("0.15")},
            positions=list(self.positions),
            orders=list(self.orders) if self.orders_readable else None,
            trades=[],
        )

    def default_confirm_texts(self, *, action_cn: str = "买开") -> tuple[list[str], dict[str, int]]:
        return (
            [
                "操作确认",
                f"合约：{self.contract_edit}",
                f"方向：{action_cn}",
                f"手数：{self.lots_edit}手",
                f"委托价：{self.price_edit}",
            ],
            {"确定": 9001, "取消": 9002},
        )


def _bind_fake_ui(stack: ExitStack, executor: WH6Executor, ui: _FakeWH6UI) -> None:
    """Wire a lightweight _FakeWH6UI into WH6Executor via unittest.mock patches."""
    active_confirm: dict = {"hwnd": None, "texts": [], "buttons": {}}

    def _prepare():
        ui.prepare_calls += 1
        ui.window_usable = True
        ui.hwnd = 2000 + ui.prepare_calls - 1
        # Sweep any safe popup sitting before prepare
        if ui.dialogs:
            decs = executor.popup_guard.sweep(list(ui.dialogs), allow_expected_confirm=False)
            blocking = executor.popup_guard.has_blocking_alert(decs)
            if blocking is not None:
                raise WH6SafetyError(blocking.reason)
        return ui.pid, ui.hwnd, ui.make_snap()

    def _dismiss(dlg: DialogObservation, btn: str | None) -> bool:
        ui.dismissed_popups.append((dlg.hwnd, btn))
        ui.dialogs[:] = [d for d in ui.dialogs if d.hwnd != dlg.hwnd]
        return True

    executor.popup_guard._dismiss_fn = _dismiss

    def _set_contract(pid, acct_hwnd, contract, *, deadline=None):
        ui.set_contract_calls += 1
        if ui.foreground_pid != ui.pid:
            # Simulate focus restored on next attempt
            ui.foreground_pid = ui.pid
            raise WH6SafetyError("输入前焦点不在 WH6 目标窗口，已放弃全局键盘输入")
        ui.contract_edit = contract
        ui.panel_contract = contract
        return contract

    def _set_lots(acct_hwnd, lots, *, pid=None):
        ui.set_lots_calls += 1
        if ui.foreground_pid != ui.pid:
            ui.foreground_pid = ui.pid
            raise WH6SafetyError("输入前焦点不在 WH6 目标窗口，已放弃全局键盘输入")
        ui.lots_edit = str(lots)

    def _set_limit_price(acct_hwnd, price, *, pid=None):
        ui.set_price_calls += 1
        if ui.foreground_pid != ui.pid:
            ui.foreground_pid = ui.pid
            raise WH6SafetyError("输入前焦点不在 WH6 目标窗口，已放弃全局键盘输入")
        ui.price_edit = str(price)

    def _set_price_mode(pid, acct_hwnd, mode, *, deadline=None):
        ui.set_price_calls += 1
        labels = {"OPPONENT": "对手价", "QUEUE": "排队价", "LAST": "最新价", "OVER": "超价", "LIMIT_BOARD": "停板价"}
        ui.price_edit = labels[mode]

    def _focus_click(hwnd: int) -> None:
        ui.trade_btn_clicks += 1
        if ui.on_trade_click is not None:
            ui.on_trade_click(ui, active_confirm)
            return
        texts, buttons = (
            ui.confirm_texts_queue.pop(0) if ui.confirm_texts_queue else ui.default_confirm_texts()
        )
        dlg = DialogObservation(
            hwnd=8000 + ui.trade_btn_clicks,
            title=texts[0] if texts else "操作确认",
            class_name="#32770",
            body_texts=tuple(texts[1:]),
            buttons=buttons,
        )
        active_confirm["hwnd"] = dlg.hwnd
        active_confirm["texts"] = texts
        active_confirm["buttons"] = buttons
        ui.confirm_dialog_visible = True
        ui.dialogs.append(dlg)

    def _click_hwnd(hwnd: int) -> None:
        if hwnd == active_confirm["buttons"].get("确定"):
            ui.confirm_clicks += 1
            ui.confirm_dialog_visible = False
            ui.dialogs[:] = [d for d in ui.dialogs if d.hwnd != active_confirm["hwnd"]]
            if ui.on_confirm_click is not None:
                ui.on_confirm_click(ui)
            else:
                ui.orders.append(
                    {
                        "合同号": f"ORD-{ui.confirm_clicks:03d}",
                        "合约": ui.contract_edit,
                        "买卖": "买",
                        "开平": "开",
                        "委托量": ui.lots_edit,
                        "状态": "全挂",
                    }
                )
        elif hwnd == active_confirm["buttons"].get("取消"):
            ui.cancel_clicks += 1
            ui.confirm_dialog_visible = False
            ui.dialogs[:] = [d for d in ui.dialogs if d.hwnd != active_confirm["hwnd"]]

    def _select_row(pid, acct_hwnd, table_aid, predicate):
        if ui.on_select_pos_row is not None:
            ui.on_select_pos_row(ui)
        return True

    stack.enter_context(patch.object(executor, "_prepare", side_effect=_prepare))
    stack.enter_context(patch.object(executor, "set_contract", side_effect=_set_contract))
    stack.enter_context(patch.object(executor, "set_lots", side_effect=_set_lots))
    stack.enter_context(patch.object(executor, "set_limit_price", side_effect=_set_limit_price))
    stack.enter_context(patch.object(executor, "set_price_mode", side_effect=_set_price_mode))
    stack.enter_context(patch.object(executor, "_read_contract_edit_text", side_effect=lambda _h: ui.contract_edit))
    stack.enter_context(patch.object(executor, "_read_lots_edit_text", side_effect=lambda _h: ui.lots_edit))
    stack.enter_context(patch.object(executor, "_read_price_edit_text", side_effect=lambda _h, _m: ui.price_edit))
    stack.enter_context(patch("bridges.wh6.executor._is_window_usable", side_effect=lambda h: ui.window_usable and h == ui.hwnd))
    stack.enter_context(patch("bridges.wh6.executor._find_child_by_aid", return_value=7001))
    stack.enter_context(patch("bridges.wh6.executor._focus_child_by_click", side_effect=_focus_click))
    stack.enter_context(patch("bridges.wh6.executor._click_hwnd", side_effect=_click_hwnd))
    stack.enter_context(patch("bridges.wh6.executor._select_list_row", side_effect=_select_row))
    stack.enter_context(patch("bridges.wh6.executor.collect_dialogs", side_effect=lambda *a, **kw: list(ui.dialogs)))
    stack.enter_context(patch("bridges.wh6.executor._read_dialog_texts", side_effect=lambda _h: (list(active_confirm["texts"]), dict(active_confirm["buttons"]))))
    stack.enter_context(patch("bridges.wh6.executor.read_account_snapshot", side_effect=lambda *a, **kw: ui.make_snap()))
    stack.enter_context(patch("bridges.wh6.executor.verify_simulation_process", side_effect=lambda *a, **kw: _fake_proc(ui.pid)))
    stack.enter_context(patch("bridges.wh6.executor.win32gui.IsWindow", side_effect=lambda h: ui.confirm_dialog_visible if h == active_confirm["hwnd"] else True))
    stack.enter_context(patch("bridges.wh6.executor.win32gui.IsWindowVisible", side_effect=lambda h: ui.confirm_dialog_visible if h == active_confirm["hwnd"] else True))
    stack.enter_context(patch("bridges.wh6.executor.time.sleep"))


class ConfirmDialogExactParserTests(unittest.TestCase):
    """R09: Label-based exact confirmation parsing (no substring confusion)."""

    def test_exact_parsing_rejects_1_vs_10_lots_similar_contract_and_price_mismatch(self) -> None:
        intent = WH6OrderIntent(contract="IF2701", action="BUY_OPEN", lots=1, price_mode="LIMIT", price="3520.0")

        # Valid inline labeled confirm dialog
        ok, step, _reason, fields = verify_confirm_dialog(
            ["操作确认", "合约：IF2701", "买卖：买", "开平：开", "手数：1手", "价格：3520"],
            intent,
        )
        self.assertTrue(ok)
        self.assertIsNone(step)
        self.assertEqual(fields.lots, 1)
        self.assertEqual(fields.price_value, Decimal("3520"))

        # Valid adjacent Static control pairs
        ok_pair, _, _, _ = verify_confirm_dialog(
            ["操作确认", "合约", "IF2701", "买卖", "买", "开平", "开", "手数", "1", "委托价", "3520.0"],
            intent,
        )
        self.assertTrue(ok_pair)

        # 10 lots MUST NOT match intent lots=1 (prevents substring '1' in '10'!)
        ok_10, step_10, _, _ = verify_confirm_dialog(
            ["操作确认", "合约：IF2701", "买开", "手数：10手", "价格：3520.0"],
            intent,
        )
        self.assertFalse(ok_10)
        self.assertEqual(step_10, OperationStep.S03_QUANTITY)

        # Similar contract name IF27010 or cy2701 vs y2701 MUST NOT match
        ok_sim, step_sim, _, _ = verify_confirm_dialog(
            ["操作确认", "合约：cy2701", "买开", "1手", "价格：3520.0"],
            WH6OrderIntent(contract="y2701", action="BUY_OPEN", lots=1, price_mode="LIMIT", price="3520.0"),
        )
        self.assertFalse(ok_sim)
        self.assertEqual(step_sim, OperationStep.S02_CONTRACT)

        # Wrong limit price 3520.2 vs 3520.0
        ok_px, step_px, _, _ = verify_confirm_dialog(
            ["操作确认", "合约：IF2701", "买开", "1手", "价格：3520.2"],
            intent,
        )
        self.assertFalse(ok_px)
        self.assertEqual(step_px, OperationStep.S04_PRICE)

        # Wrong direction/offset
        ok_act, step_act, _, _ = verify_confirm_dialog(
            ["操作确认", "合约：IF2701", "卖开", "1手", "价格：3520.0"],
            intent,
        )
        self.assertFalse(ok_act)
        self.assertEqual(step_act, OperationStep.S05_ACTION)

        # Price mode mismatch (expected OPPONENT 对手价, got 停板价)
        ok_mode, step_mode, _, _ = verify_confirm_dialog(
            ["操作确认", "合约：IF2701", "买开", "1手", "出价：停板价"],
            WH6OrderIntent(contract="IF2701", action="BUY_OPEN", lots=1, price_mode="OPPONENT"),
        )
        self.assertFalse(ok_mode)
        self.assertEqual(step_mode, OperationStep.S04_PRICE)

        # Price mode exact match (对手价)
        ok_opp, _, _, _ = verify_confirm_dialog(
            ["操作确认", "合约：IF2701", "买开", "1手", "出价：对手价"],
            WH6OrderIntent(contract="IF2701", action="BUY_OPEN", lots=1, price_mode="OPPONENT"),
        )
        self.assertTrue(ok_opp)

        # Unparseable lots (e.g. '1' only inside contract IF2701, no lots field) -> MUST reject!
        ok_missing, step_missing, _, _ = verify_confirm_dialog(
            ["操作确认", "合约：IF2701", "买开", "价格：3520.0"],
            intent,
        )
        self.assertFalse(ok_missing)
        self.assertEqual(step_missing, OperationStep.S03_QUANTITY)

    def test_real_wh6_ver68964_csv_confirm_dialog_format(self) -> None:
        """Exact WH6 Ver6.8.964 dialog format: '确定要发出委托？\\r\\n\\r\\nsc2701, 588.8, 买, 开, 1手'."""
        open_intent = WH6OrderIntent(contract="sc2701", action="BUY_OPEN", lots=1, price_mode="LIMIT", price="588.8")
        ok, step, reason, fields = verify_confirm_dialog(
            ["操作确认", "取消", "下单不再弹出此提示", "确定要发出委托？\r\n\r\nsc2701, 588.8, 买, 开, 1手", "确定"],
            open_intent,
        )
        self.assertTrue(ok, reason)
        self.assertIsNone(step)
        self.assertEqual(fields.contract, "sc2701")
        self.assertEqual(fields.price_value, Decimal("588.8"))
        self.assertEqual(fields.direction, "买")
        self.assertEqual(fields.offset, "开")
        self.assertEqual(fields.lots, 1)

        # Close-today with OPPONENT price mode
        close_intent = WH6OrderIntent(contract="sc2701", action="SELL_CLOSE", lots=1, price_mode="OPPONENT")
        ok_c, step_c, reason_c, fields_c = verify_confirm_dialog(
            ["操作确认", "确定要发出委托？\r\n\r\nsc2701, 对手价, 卖, 平今, 1手", "确定", "取消"],
            close_intent,
        )
        self.assertTrue(ok_c, reason_c)
        self.assertIsNone(step_c)
        self.assertEqual(fields_c.price_mode, "对手价")
        self.assertEqual(fields_c.direction, "卖")
        self.assertEqual(fields_c.offset, "平")

        # Real WH6 format still strictly rejects 10 lots vs 1 lot and wrong price
        ok_10, step_10, _, _ = verify_confirm_dialog(
            ["操作确认", "确定要发出委托？\r\n\r\nsc2701, 588.8, 买, 开, 10手", "确定", "取消"],
            open_intent,
        )
        self.assertFalse(ok_10)
        self.assertEqual(step_10, OperationStep.S03_QUANTITY)

        ok_px, step_px, _, _ = verify_confirm_dialog(
            ["操作确认", "确定要发出委托？\r\n\r\nsc2701, 589.0, 买, 开, 1手", "确定", "取消"],
            open_intent,
        )
        self.assertFalse(ok_px)
        self.assertEqual(step_px, OperationStep.S04_PRICE)


class WH6OperationRecoveryMatrixTests(unittest.TestCase):
    """Fault-injection tests covering R01-R16."""

    def test_r01_mouse_moved_unchanged_ui_continues_without_resetting_steps(self) -> None:
        ui = _FakeWH6UI(contract_edit="IF2701", panel_contract="IF2701", lots_edit="1", price_edit="3520.0")
        executor = WH6Executor(pid=5001)
        intent = WH6OrderIntent(contract="IF2701", action="BUY_OPEN", lots=1, price_mode="LIMIT", price="3520.0")
        with ExitStack() as stack:
            _bind_fake_ui(stack, executor, ui)
            res = executor.submit_order(intent)
        self.assertTrue(res.ok)
        self.assertEqual(res.reconciled_status, "ORDER:全挂:ORD-001")
        # Already matching steps used CONTINUE without rewriting any field
        self.assertEqual(ui.set_contract_calls, 0)
        self.assertEqual(ui.set_lots_calls, 0)
        self.assertEqual(ui.set_price_calls, 0)
        self.assertEqual(ui.confirm_clicks, 1)

    def test_r02_focus_lost_sends_zero_keys_to_foreign_window_and_clipboard_respects_user_edit(self) -> None:
        # 1) _send_text refuses to emit any keybd_event when foreground belongs to another PID
        with (
            patch("bridges.wh6.executor._ensure_input_focus", return_value=False),
            patch("bridges.wh6.executor.win32api.keybd_event") as mock_key,
        ):
            with self.assertRaises(WH6SafetyError):
                _send_text(101, "IF2701", press_enter=True, pid=5001, account_hwnd=2000)
            mock_key.assert_not_called()

        # 2) Executor recovers from transient focus loss during S03 and succeeds
        ui = _FakeWH6UI(contract_edit="IF2701", panel_contract="IF2701", lots_edit="9", price_edit="3520.0")
        ui.foreground_pid = 9999  # foreign app initially holds focus
        executor = WH6Executor(pid=5001)
        intent = WH6OrderIntent(contract="IF2701", action="BUY_OPEN", lots=1, price_mode="LIMIT", price="3520.0")
        with ExitStack() as stack:
            _bind_fake_ui(stack, executor, ui)
            res = executor.submit_order(intent)
        self.assertTrue(res.ok)
        self.assertEqual(ui.set_lots_calls, 2)  # 1 failed focus check + 1 recovered retry
        self.assertEqual(ui.confirm_clicks, 1)

        # 3) _set_via_clipboard does NOT overwrite user's newly copied clipboard if sequence number changed
        set_data_calls: list = []

        class _FakeClipboard:
            def OpenClipboard(self): pass
            def CloseClipboard(self): pass
            def EmptyClipboard(self): pass
            def SetClipboardData(self, fmt, data):
                set_data_calls.append((fmt, data))

        fake_cb = _FakeClipboard()
        with (
            patch.dict(sys.modules, {"win32clipboard": fake_cb}),
            patch("bridges.wh6.executor._ensure_input_focus", return_value=True),
            patch("bridges.wh6.executor._snapshot_clipboard", return_value=[(13, "old_user_text")]),
            patch("bridges.wh6.executor._get_clipboard_sequence_number", side_effect=[100, 101]),
            patch("bridges.wh6.executor._send_message_timeout", return_value=0),
            patch("bridges.wh6.executor._foreground_belongs_to_pid", return_value=True),
            patch("bridges.wh6.executor.win32api.keybd_event"),
            patch("bridges.wh6.executor.time.sleep"),
        ):
            ok = _set_via_clipboard(101, "IF2701", pid=5001, account_hwnd=2000)
        self.assertTrue(ok)
        # Only wrote "IF2701"; did NOT restore "old_user_text" because user updated clipboard (seq 100 -> 101)
        self.assertEqual([d for _f, d in set_data_calls], ["IF2701"])

    def test_r03_deleted_contract_edit_with_cached_panel_triggers_reentry(self) -> None:
        # Panel still displays IF2701, but user pressed Delete in contract edit box!
        ui = _FakeWH6UI(contract_edit="", panel_contract="IF2701", lots_edit="1", price_edit="3520.0")
        executor = WH6Executor(pid=5001)
        intent = WH6OrderIntent(contract="IF2701", action="BUY_OPEN", lots=1, price_mode="LIMIT", price="3520.0")
        with ExitStack() as stack:
            _bind_fake_ui(stack, executor, ui)
            res = executor.submit_order(intent)
        self.assertTrue(res.ok)
        self.assertEqual(ui.set_contract_calls, 1)
        self.assertEqual(ui.contract_edit, "IF2701")

    def test_r04_and_r05_user_modifies_lots_or_price_rolls_back_to_earliest_failed_step(self) -> None:
        ui = _FakeWH6UI(contract_edit="IF2701", panel_contract="IF2701", lots_edit="1", price_edit="3520.0")
        executor = WH6Executor(pid=5001)
        intent = WH6OrderIntent(contract="IF2701", action="BUY_OPEN", lots=2, price_mode="LIMIT", price="3525.0")
        tampered = {"done": False}

        orig_verify = executor._verify_all_s06

        def _tamper_before_first_s06(ctx, it):
            if not tampered["done"]:
                tampered["done"] = True
                # User changed lots AND price after S03/S04
                ui.lots_edit = "8"
                ui.price_edit = "3999.0"
            return orig_verify(ctx, it)

        with ExitStack() as stack:
            _bind_fake_ui(stack, executor, ui)
            stack.enter_context(patch.object(executor, "_verify_all_s06", side_effect=_tamper_before_first_s06))
            res = executor.submit_order(intent)
        self.assertTrue(res.ok)
        # Rolled back to earliest drifted step S03 (did NOT redo S01 or S02!), repaired lots + price
        self.assertEqual(ui.prepare_calls, 1)
        self.assertEqual(ui.set_contract_calls, 0)
        self.assertEqual(ui.set_lots_calls, 2)
        self.assertEqual(ui.set_price_calls, 2)
        self.assertEqual(ui.lots_edit, "2")
        self.assertEqual(ui.price_edit, "3525.0")

    def test_r06_selecting_position_row_resets_lots_and_price_recovers_via_s06(self) -> None:
        ui = _FakeWH6UI(
            contract_edit="IF2701",
            panel_contract="IF2701",
            lots_edit="1",
            price_edit="对手价",
            positions=[{"合约": "IF2701", "方向": "多", "总仓": "3"}],
        )
        reset_once = {"done": False}

        def _row_click_resets_fields(fake_ui: _FakeWH6UI) -> None:
            if not reset_once["done"]:
                reset_once["done"] = True
                fake_ui.lots_edit = "3"
                fake_ui.price_edit = "排队价"

        ui.on_select_pos_row = _row_click_resets_fields
        ui.confirm_texts_queue.append(
            (["操作确认", "合约：IF2701", "卖平", "1手", "出价：对手价"], {"确定": 9001, "取消": 9002})
        )
        ui.on_confirm_click = lambda u: u.orders.append(
            {"合同号": "ORD-CLS-1", "合约": "IF2701", "买卖": "卖", "开平": "平", "委托量": "1", "状态": "全成"}
        )

        executor = WH6Executor(pid=5001)
        intent = WH6OrderIntent(contract="IF2701", action="SELL_CLOSE", lots=1, price_mode="OPPONENT")
        with ExitStack() as stack:
            _bind_fake_ui(stack, executor, ui)
            res = executor.submit_order(intent)
        self.assertTrue(res.ok)
        self.assertEqual(res.reconciled_status, "ORDER:全成:ORD-CLS-1")
        self.assertEqual(ui.lots_edit, "1")
        self.assertEqual(ui.price_edit, "对手价")
        self.assertEqual(ui.confirm_clicks, 1)

    def test_r07_account_window_closed_restarts_s01_with_fresh_hwnd(self) -> None:
        ui = _FakeWH6UI(contract_edit="IF2701", panel_contract="IF2701", lots_edit="1", price_edit="3520.0")
        executor = WH6Executor(pid=5001)
        intent = WH6OrderIntent(contract="IF2701", action="BUY_OPEN", lots=1, price_mode="LIMIT", price="3520.0")
        closed_once = {"done": False}
        orig_verify = executor._verify_all_s06

        def _close_window_before_s06(ctx, it):
            if not closed_once["done"]:
                closed_once["done"] = True
                ui.window_usable = False
            return orig_verify(ctx, it)

        with ExitStack() as stack:
            _bind_fake_ui(stack, executor, ui)
            stack.enter_context(patch.object(executor, "_verify_all_s06", side_effect=_close_window_before_s06))
            res = executor.submit_order(intent)
        self.assertTrue(res.ok)
        self.assertEqual(ui.prepare_calls, 2)
        self.assertEqual(ui.hwnd, 2001)  # fresh HWND acquired after S01 restart

    def test_r08_safe_announcement_popup_dismissed_and_order_completes(self) -> None:
        ui = _FakeWH6UI(contract_edit="IF2701", panel_contract="IF2701", lots_edit="1", price_edit="3520.0")
        ui.dialogs.append(
            DialogObservation(
                hwnd=6001,
                title="温馨提示",
                class_name="#32770",
                body_texts=("今日不再弹出",),
                buttons={"我知道了": 6002},
            )
        )
        executor = WH6Executor(pid=5001)
        intent = WH6OrderIntent(contract="IF2701", action="BUY_OPEN", lots=1, price_mode="LIMIT", price="3520.0")
        with ExitStack() as stack:
            _bind_fake_ui(stack, executor, ui)
            res = executor.submit_order(intent)
        self.assertTrue(res.ok)
        self.assertEqual(ui.dismissed_popups, [(6001, "我知道了")])

    def test_r09_confirm_mismatch_cancels_and_rolls_back_only_when_provably_unsent(self) -> None:
        # (a) First confirm shows 10手 instead of 1手 -> canceled & verified 0 new orders -> rolls back & succeeds
        ui = _FakeWH6UI(contract_edit="IF2701", panel_contract="IF2701", lots_edit="1", price_edit="3520.0")
        ui.confirm_texts_queue.append(
            (["操作确认", "合约：IF2701", "买开", "手数：10手", "价格：3520.0"], {"确定": 9001, "取消": 9002})
        )
        ui.confirm_texts_queue.append(
            (["操作确认", "合约：IF2701", "买开", "手数：1手", "价格：3520.0"], {"确定": 9001, "取消": 9002})
        )
        executor = WH6Executor(pid=5001)
        intent = WH6OrderIntent(contract="IF2701", action="BUY_OPEN", lots=1, price_mode="LIMIT", price="3520.0")
        with ExitStack() as stack:
            _bind_fake_ui(stack, executor, ui)
            res = executor.submit_order(intent)
        self.assertTrue(res.ok)
        self.assertEqual(ui.cancel_clicks, 1)
        self.assertEqual(ui.confirm_clicks, 1)

        # (b) Confirm mismatches AND orders table becomes unreadable -> MUST NOT roll back, returns UNKNOWN!
        ui2 = _FakeWH6UI(contract_edit="IF2701", panel_contract="IF2701", lots_edit="1", price_edit="3520.0")

        def _mismatch_and_unreadable(fake_ui: _FakeWH6UI, active_confirm: dict) -> None:
            texts = ["操作确认", "合约：IF2701", "买开", "手数：10手", "价格：3520.0"]
            buttons = {"确定": 9001, "取消": 9002}
            dlg = DialogObservation(hwnd=8100, title="操作确认", class_name="#32770", body_texts=tuple(texts[1:]), buttons=buttons)
            active_confirm.update(hwnd=dlg.hwnd, texts=texts, buttons=buttons)
            fake_ui.confirm_dialog_visible = True
            fake_ui.dialogs.append(dlg)
            fake_ui.orders_readable = False  # post-cancel order verification cannot read orders!

        ui2.on_trade_click = _mismatch_and_unreadable
        executor2 = WH6Executor(pid=5001)
        with ExitStack() as stack:
            _bind_fake_ui(stack, executor2, ui2)
            res2 = executor2.submit_order(intent)
        self.assertFalse(res2.ok)
        self.assertFalse(res2.definitely_not_sent)
        self.assertEqual(ui2.trade_btn_clicks, 1)
        self.assertEqual(ui2.confirm_clicks, 0)
        self.assertEqual(WH6Bridge._map_execution_status(res2), OrderStatus.UNKNOWN)

    def test_r10_confirm_disappears_but_order_submitted_reconciles_single_send(self) -> None:
        ui = _FakeWH6UI(contract_edit="IF2701", panel_contract="IF2701", lots_edit="1", price_edit="3520.0")

        def _direct_submit_no_dialog(fake_ui: _FakeWH6UI, _active: dict) -> None:
            # Simulates direct-submit or user hitting Enter before dialog is observed
            fake_ui.orders.append(
                {"合同号": "ORD-R10", "合约": "IF2701", "买卖": "买", "开平": "开", "委托量": "1", "状态": "全挂"}
            )

        ui.on_trade_click = _direct_submit_no_dialog
        executor = WH6Executor(pid=5001)
        intent = WH6OrderIntent(contract="IF2701", action="BUY_OPEN", lots=1, price_mode="LIMIT", price="3520.0")
        clock = {"t": 0.0}

        def _fake_sleep(dt: float = 0.0) -> None:
            clock["t"] += max(0.5, float(dt))

        with ExitStack() as stack:
            _bind_fake_ui(stack, executor, ui)
            stack.enter_context(patch("bridges.wh6.executor.time.sleep", side_effect=_fake_sleep))
            stack.enter_context(patch("bridges.wh6.executor.time.monotonic", side_effect=lambda: clock["t"]))
            res = executor.submit_order(intent)
        self.assertTrue(res.ok)
        self.assertEqual(res.reason, "CONFIRMED_NO_DIALOG")
        self.assertEqual(res.reconciled_status, "ORDER:全挂:ORD-R10")
        self.assertEqual(ui.trade_btn_clicks, 1)

    def test_r12_persistent_interference_exits_bounded_and_budget_fits_inside_watchdog(self) -> None:
        ui = _FakeWH6UI(contract_edit="IF2701", panel_contract="IF2701", lots_edit="9", price_edit="3520.0")
        executor = WH6Executor(pid=5001, max_step_retries=2, max_full_restarts=1)
        intent = WH6OrderIntent(contract="IF2701", action="BUY_OPEN", lots=1, price_mode="LIMIT", price="3520.0")
        with ExitStack() as stack:
            _bind_fake_ui(stack, executor, ui)
            stack.enter_context(
                patch.object(executor, "set_lots", side_effect=WH6SafetyError("持续焦点丢失"))
            )
            res = executor.submit_order(intent)
        self.assertFalse(res.ok)
        self.assertTrue(res.definitely_not_sent)
        self.assertIn("RECOVERY_EXHAUSTED", res.reason)
        self.assertEqual(ui.trade_btn_clicks, 0)
        self.assertGreater(len(res.diagnostic_events), 0)

        # Verify default Watchdog operation_timeout_seconds (25s) strictly exceeds Executor budget (22s)
        cfg = RecoveryConfig()
        self.assertGreaterEqual(cfg.operation_timeout_seconds, 25.0)
        bridge = WH6Bridge(pid=5001, recovery_config=cfg, auto_start_watchdog=False)
        bridge._bind_process(_fake_proc(5001))
        assert bridge._executor is not None
        self.assertLess(bridge._executor.operation_budget_seconds, cfg.operation_timeout_seconds)

    def test_r13_strategy_stopped_during_recovery_aborts_before_s07(self) -> None:
        ui = _FakeWH6UI(contract_edit="IF2701", panel_contract="IF2701", lots_edit="9", price_edit="3520.0")
        executor = WH6Executor(pid=5001)
        intent = WH6OrderIntent(contract="IF2701", action="BUY_OPEN", lots=1, price_mode="LIMIT", price="3520.0")
        stopped = {"flag": False}

        def _set_lots_then_stop(acct_hwnd, lots, *, pid=None):
            ui.lots_edit = str(lots)
            stopped["flag"] = True  # user clicks Stop right during preparation!

        with ExitStack() as stack:
            _bind_fake_ui(stack, executor, ui)
            stack.enter_context(patch.object(executor, "set_lots", side_effect=_set_lots_then_stop))
            res = executor.submit_order(
                intent,
                check_execution_allowed=lambda: (not stopped["flag"], "STRATEGY_STOPPED"),
            )
        self.assertFalse(res.ok)
        self.assertTrue(res.definitely_not_sent)
        self.assertEqual(res.reason, "INTENT_EXPIRED:STRATEGY_STOPPED")
        self.assertEqual(ui.trade_btn_clicks, 0)

    def test_r14_cancel_checks_terminal_first_reselects_wrong_row_and_checks_confirm_dialog(self) -> None:
        executor = WH6Executor(pid=5001)

        # (a) Order already FILLED -> returns FILLED without clicking cancel_btn!
        snap_filled = WH6RawSnapshot(
            captured_at="2026-12-18T10:00:00+08:00",
            process=_fake_proc(5001),
            account_hwnd=2000,
            account_window_minimized=False,
            current_contract="IF2701",
            funds={},
            positions=[],
            orders=[{"合同号": "ORD-DONE", "合约": "IF2701", "状态": "全成", "已成交": "2"}],
            trades=[],
        )
        with (
            patch.object(executor, "_prepare", return_value=(5001, 2000, snap_filled)),
            patch("bridges.wh6.executor._click_hwnd") as mock_click,
        ):
            res_done = executor._cancel_order_locked("ORD-DONE", dry_run=False)
        self.assertFalse(res_done.ok)
        self.assertTrue(res_done.reason.startswith("FILLED:"))
        self.assertEqual(res_done.filled_quantity, 2)
        mock_click.assert_not_called()

        # (b) User changes selected row before cancel click -> re-selects target & cancels remaining of PARTIAL fill
        snap_partial = WH6RawSnapshot(
            captured_at="2026-12-18T10:00:00+08:00",
            process=_fake_proc(5001),
            account_hwnd=2000,
            account_window_minimized=False,
            current_contract="IF2701",
            funds={},
            positions=[],
            orders=[{"合同号": "ORD-PART", "合约": "IF2701", "状态": "部成", "已成交": "1"}],
            trades=[],
        )
        snap_canceled = WH6RawSnapshot(
            captured_at="2026-12-18T10:00:01+08:00",
            process=_fake_proc(5001),
            account_hwnd=2000,
            account_window_minimized=False,
            current_contract="IF2701",
            funds={},
            positions=[],
            orders=[{"合同号": "ORD-PART", "合约": "IF2701", "状态": "部成已撤", "已成交": "1"}],
            trades=[],
        )
        select_calls = []
        with (
            patch.object(executor, "_prepare", return_value=(5001, 2000, snap_partial)),
            patch("bridges.wh6.executor._select_list_row", side_effect=lambda *a: select_calls.append(1) or True),
            # First read shows user clicked WRONG-999; second read confirms ORD-PART!
            patch(
                "bridges.wh6.executor._read_selected_list_row",
                side_effect=[{"合同号": "WRONG-999"}, {"合同号": "ORD-PART"}],
            ),
            patch("bridges.wh6.executor._find_child_by_aid", return_value=7777),
            patch("bridges.wh6.executor._click_hwnd") as mock_click2,
            patch(
                "bridges.wh6.executor.collect_dialogs",
                side_effect=[
                    [DialogObservation(hwnd=8801, title="撤单确认", class_name="#32770", body_texts=("合同号：ORD-PART",), buttons={"确定": 9101, "取消": 9102})],
                    [],
                ],
            ),
            patch(
                "bridges.wh6.executor._read_dialog_texts",
                return_value=(["撤单确认", "合同号：ORD-PART"], {"确定": 9101, "取消": 9102}),
            ),
            patch("bridges.wh6.executor.read_account_snapshot", return_value=snap_canceled),
            patch("bridges.wh6.executor.time.sleep"),
        ):
            res_part = executor._cancel_order_locked("ORD-PART", dry_run=False)
        self.assertEqual(len(select_calls), 2)
        self.assertTrue(res_part.ok)
        self.assertEqual(res_part.reason, "CANCELED")
        self.assertEqual(res_part.filled_quantity, 1)
        # Clicked cancel_btn once (7777) and confirm once (9101) — never repeated!
        self.assertEqual([c.args[0] for c in mock_click2.call_args_list], [7777, 9101])

        # (c) Cancel confirm dialog mentioning a different 合同号 is rejected cleanly
        ok_bad, _detail = verify_cancel_confirm_dialog(["撤单确认", "合同号：OTHER-888"], "ORD-PART")
        self.assertFalse(ok_bad)

    def test_ensure_account_window_settle_guard_and_hotkey_retry(self) -> None:
        """Auto-appearing account window avoids Ctrl+~ toggle; dropped first Ctrl+~ retries once."""
        from bridges.wh6 import window as wh6_win

        proc = WH6ProcessInfo(
            pid=5001,
            exe_path=r"D:\wh6\mytrader_wh.exe",
            main_hwnd=1001,
            wh6_version="6.8.964",
            masked_account="151*****896",
            caption="wh6 模拟",
        )
        # (a) Window appears during post-login settle -> returns without sending Ctrl+~
        clock_a = {"t": 0.0}

        def _sleep_a(dt: float) -> None:
            clock_a["t"] += dt

        with (
            patch("bridges.wh6.window.verify_simulation_process", return_value=proc),
            patch("bridges.wh6.window.restore_and_focus"),
            patch("bridges.wh6.window.find_account_window", side_effect=[None, None, 4321]),
            patch("bridges.wh6.window._send_ctrl_tilde") as mock_hotkey_a,
            patch("bridges.wh6.window.time.monotonic", side_effect=lambda: clock_a["t"]),
            patch("bridges.wh6.window.time.sleep", side_effect=_sleep_a),
        ):
            hwnd_a = wh6_win.ensure_account_window(5001, open_if_missing=True, timeout=4.0)
        self.assertEqual(hwnd_a, 4321)
        mock_hotkey_a.assert_not_called()

        # (b) First Ctrl+~ dropped; second attempt opens stably -> returns HWND with 2 hotkey sends
        clock_b = {"t": 0.0}
        hotkey_count = {"n": 0}

        def _sleep_b(dt: float) -> None:
            clock_b["t"] += dt

        def _hotkey_b() -> None:
            hotkey_count["n"] += 1

        def _find_b(_pid: int) -> int | None:
            return 8765 if hotkey_count["n"] >= 2 else None

        with (
            patch("bridges.wh6.window.verify_simulation_process", return_value=proc),
            patch("bridges.wh6.window.restore_and_focus"),
            patch("bridges.wh6.window.find_account_window", side_effect=_find_b),
            patch("bridges.wh6.window._send_ctrl_tilde", side_effect=_hotkey_b),
            patch("bridges.wh6.window.time.monotonic", side_effect=lambda: clock_b["t"]),
            patch("bridges.wh6.window.time.sleep", side_effect=_sleep_b),
        ):
            hwnd_b = wh6_win.ensure_account_window(5001, open_if_missing=True, timeout=6.0)
        self.assertEqual(hwnd_b, 8765)
        self.assertEqual(hotkey_count["n"], 2)


if __name__ == "__main__":
    unittest.main()
