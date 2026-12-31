"""Safety-guarded WH6 desktop order/close/cancel executor."""

from __future__ import annotations

import ctypes
import re
import threading
import time
from typing import Any, Callable, Sequence
from uuid import uuid4

import win32api
import win32con
import win32gui
import win32process

try:
    ctypes.WinDLL("user32", use_last_error=True).SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
except (AttributeError, OSError):
    pass

from bridges.wh6.confirm_parser import (
    _COMBINED_ACTION_RE,
    _CONTRACT_LABEL_RE,
    _CONTRACT_TOKEN_RE,
    _DIR_LABEL_RE,
    _LIMIT_PRICE_RE,
    _LOTS_LABEL_RE,
    _LOTS_UNIT_RE,
    _OFFSET_LABEL_RE,
    _ORDER_ID_LABEL_RE,
    _PRICE_LABEL_RE,
    _WH6_CSV_CONFIRM_RE,
    _find_new_matching_rows,
    _order_row_offset_token,
    _order_row_qty,
    _order_row_side_token,
    _row_matches_intent,
    _unassigned_row_signature,
    build_order_baseline,
    parse_confirm_dialog_fields,
    verify_cancel_confirm_dialog,
    verify_confirm_dialog,
)
from bridges.wh6.executor_models import (
    _ACTION_EXPECTATIONS,
    _PRICE_MODE_LABELS,
    ConfirmDialogFields,
    ExecutionResult,
    OperationContext,
    OperationStep,
    OrderIntent,
    RecoveryAction,
    _parse_decimal_exact,
    _prices_equal,
)
from bridges.wh6.guard import WH6SafetyError, read_window_text, verify_simulation_process
from bridges.wh6.reader import AccountSnapshot, read_account_snapshot
from bridges.wh6.status import parse_row_filled_qty, parse_wh6_nonneg_int, parse_wh6_order_status
from bridges.wh6.ui_input import (
    _EN_US_HKL,
    _INPUT,
    _INPUT_KEYBOARD,
    _INPUT_UNION,
    _KEYBDINPUT,
    _KEYEVENTF_KEYUP,
    _KEYEVENTF_UNICODE,
    _MOUSEINPUT,
    _WM_INPUTLANGCHANGEREQUEST,
    _click_hwnd,
    _ensure_input_focus,
    _find_child_by_aid,
    _find_modal_dialog,
    _focus_child_by_click,
    _foreground_belongs_to_pid,
    _get_clipboard_sequence_number,
    _get_uia,
    _is_point_inside_hwnd,
    _is_window_usable,
    _point_belongs_to_pid,
    _read_control_text,
    _read_dialog_texts,
    _read_selected_list_row,
    _select_list_row,
    _send_escape_if_focused,
    _send_message_timeout,
    _send_unicode_char,
    _set_via_uia_value,
    _snapshot_clipboard,
    _visible_price_edit,
    ensure_english_ime,
)
from bridges.wh6.ui_tree import (
    DialogObservation,
    PopupCategory,
    PopupDecision,
    PopupGuard,
    ScreenClassifier,
    UIRouter,
    WH6UIMap,
    collect_dialogs,
    collect_visible_windows,
    dismiss_dialog,
    execute_ui_transition,
    load_ui_map,
)
from bridges.wh6.window import ensure_account_window, restore_and_focus
from contracts import BridgeError, OrderStatus


def _send_text(
    hwnd: int,
    text: str,
    *,
    press_enter: bool = False,
    pid: int | None = None,
    account_hwnd: int | None = None,
) -> None:
    if pid is not None and account_hwnd is not None:
        if not _ensure_input_focus(pid, account_hwnd, hwnd):
            raise WH6SafetyError("输入前焦点不在 WH6 目标窗口，已放弃全局键盘输入")
    else:
        _focus_child_by_click(hwnd)
    win32api.keybd_event(win32con.VK_END, 0, win32con.KEYEVENTF_EXTENDEDKEY, 0)
    win32api.keybd_event(win32con.VK_END, 0, win32con.KEYEVENTF_EXTENDEDKEY | win32con.KEYEVENTF_KEYUP, 0)
    time.sleep(0.02)
    for _ in range(24):
        if pid is not None and not _foreground_belongs_to_pid(pid):
            raise WH6SafetyError("清空输入过程中焦点移出 WH6 窗口，已中止输入")
        win32api.keybd_event(win32con.VK_BACK, 0, 0, 0)
        win32api.keybd_event(win32con.VK_BACK, 0, win32con.KEYEVENTF_KEYUP, 0)
    time.sleep(0.03)
    for ch in text:
        if pid is not None and not _foreground_belongs_to_pid(pid):
            raise WH6SafetyError("键入文本过程中焦点移出 WH6 窗口，已中止输入")
        _send_unicode_char(hwnd, ch)
        time.sleep(0.02)
    if press_enter:
        if pid is not None and not _foreground_belongs_to_pid(pid):
            raise WH6SafetyError("发送 Enter 前焦点移出 WH6 窗口，已中止输入")
        time.sleep(0.05)
        win32api.keybd_event(win32con.VK_RETURN, 0, 0, 0)
        win32api.keybd_event(win32con.VK_RETURN, 0, win32con.KEYEVENTF_KEYUP, 0)


def _set_via_clipboard(
    hwnd: int,
    text: str,
    *,
    press_enter: bool = False,
    pid: int | None = None,
    account_hwnd: int | None = None,
) -> bool:
    """Clear via Win32 EM_SETSEL+WM_CLEAR and paste with full backup (never clobbering user edits)."""
    import win32clipboard

    if pid is not None and account_hwnd is not None:
        if not _ensure_input_focus(pid, account_hwnd, hwnd):
            return False

    backup: list[tuple[int, Any]] | None = None
    seq_after_write: int | None = None
    try:
        win32clipboard.OpenClipboard()
        try:
            backup = _snapshot_clipboard(win32clipboard)
            if backup is None:
                # Non-restorable clipboard content (e.g. raw GDI handle): skip clipboard to avoid data loss.
                return False
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text)
        finally:
            win32clipboard.CloseClipboard()
        seq_after_write = _get_clipboard_sequence_number()
    except Exception:
        return False

    try:
        if pid is not None and account_hwnd is not None:
            if not _ensure_input_focus(pid, account_hwnd, hwnd):
                return False
        else:
            _focus_child_by_click(hwnd)
        _send_message_timeout(hwnd, win32con.EM_SETSEL, 0, -1)
        _send_message_timeout(hwnd, win32con.WM_CLEAR, 0, 0)
        time.sleep(0.02)
        if pid is not None and not _foreground_belongs_to_pid(pid):
            return False
        win32api.keybd_event(win32con.VK_CONTROL, 0, 0, 0)
        win32api.keybd_event(ord("V"), 0, 0, 0)
        time.sleep(0.02)
        win32api.keybd_event(ord("V"), 0, win32con.KEYEVENTF_KEYUP, 0)
        win32api.keybd_event(win32con.VK_CONTROL, 0, win32con.KEYEVENTF_KEYUP, 0)
        if press_enter:
            if pid is not None and not _foreground_belongs_to_pid(pid):
                return False
            time.sleep(0.04)
            win32api.keybd_event(win32con.VK_RETURN, 0, 0, 0)
            win32api.keybd_event(win32con.VK_RETURN, 0, win32con.KEYEVENTF_KEYUP, 0)
        return True
    except Exception:
        return False
    finally:
        # Never overwrite user's clipboard if they copied new content during our paste
        current_seq = _get_clipboard_sequence_number()
        if seq_after_write is None or current_seq is None or current_seq == seq_after_write:
            try:
                win32clipboard.OpenClipboard()
                try:
                    win32clipboard.EmptyClipboard()
                    for fmt, data in backup or ():
                        try:
                            win32clipboard.SetClipboardData(fmt, data)
                        except Exception:
                            continue
                finally:
                    win32clipboard.CloseClipboard()
            except Exception:
                pass


def _set_text_fast(
    hwnd: int,
    text: str,
    *,
    press_enter: bool = False,
    case_insensitive: bool = False,
    pid: int | None = None,
    account_hwnd: int | None = None,
) -> str:
    """Set control text using live-verified priority: UIA ValuePattern -> Clipboard -> SendInput."""

    def _matches(val: str) -> bool:
        return val.upper() == text.upper() if case_insensitive else val == text

    if pid is not None and account_hwnd is not None:
        if not _ensure_input_focus(pid, account_hwnd, hwnd):
            raise WH6SafetyError("目标输入框焦点校验失败（前景窗口非 WH6），已中止输入")

    if _set_via_uia_value(hwnd, text, press_enter=press_enter, pid=pid, account_hwnd=account_hwnd):
        time.sleep(0.06)
        if _matches(_read_control_text(hwnd)):
            return "UIA_VALUE"

    if _set_via_clipboard(hwnd, text, press_enter=press_enter, pid=pid, account_hwnd=account_hwnd):
        time.sleep(0.06)
        if _matches(_read_control_text(hwnd)):
            return "CLIPBOARD"

    _send_text(hwnd, text, press_enter=press_enter, pid=pid, account_hwnd=account_hwnd)
    return "SEND_TEXT"


WH6_UI_LOCK = threading.RLock()


_LOCAL_PRE_SEND_REJECT_KEYWORDS = (
    "资金不足",
    "可用资金不足",
    "保证金不足",
    "可平",
    "持仓不足",
    "已闭市",
    "非交易时间",
    "不在交易",
    "超过允许",
    "最小变动",
    "涨跌停",
    "价格超出",
    "不能进行撤单",
    "无法撤单",
    "不可撤",
)
_AMBIGUOUS_POST_SEND_ALERT_KEYWORDS = (
    "断线",
    "连接断开",
    "网络断开",
    "交易回报",
    "异地登录",
    "警告",
)


def _is_clear_local_pre_send_reject(dlg: Any) -> bool:
    """Return True only for unambiguous local pre-submit validation rejections (never disconnect/network alerts)."""
    title = str(getattr(dlg, "title", "") or "")
    body = " ".join(str(t) for t in (getattr(dlg, "body_texts", ()) or ()))
    combined = f"{title} {body}"
    if any(tok in combined for tok in _AMBIGUOUS_POST_SEND_ALERT_KEYWORDS):
        return False
    return any(tok in combined for tok in _LOCAL_PRE_SEND_REJECT_KEYWORDS)


class WH6Executor:
    """Guarded WH6 desktop executor. Always validates simulation lock & confirmation dialogs."""

    _lock = WH6_UI_LOCK

    def __init__(
        self,
        pid: int | None = None,
        *,
        expected_account: str | None = None,
        ui_map: WH6UIMap | None = None,
        popup_guard: PopupGuard | None = None,
        ui_router: UIRouter | None = None,
        operation_budget_seconds: float = 20.0,
        reconcile_reserve_seconds: float = 3.0,
        max_step_retries: int = 2,
        max_full_restarts: int = 1,
    ) -> None:
        self.pid = pid
        self.expected_account = expected_account.strip() if expected_account else None
        self.ui_map = ui_map or load_ui_map()
        self.popup_guard = popup_guard or PopupGuard(self.ui_map, dismiss_fn=dismiss_dialog)
        self.classifier = ScreenClassifier(self.ui_map)
        self.ui_router = ui_router or UIRouter(
            self.ui_map,
            classifier=self.classifier,
            popup_guard=self.popup_guard,
        )
        self.operation_budget_seconds = max(4.0, float(operation_budget_seconds))
        self.reconcile_reserve_seconds = max(
            1.0, min(float(reconcile_reserve_seconds), self.operation_budget_seconds * 0.5)
        )
        self.max_step_retries = max(0, int(max_step_retries))
        self.max_full_restarts = max(0, int(max_full_restarts))

    def _aid(self, control_name: str, default: int, *, use_fallback: bool = False) -> int:
        spec = self.ui_map.get_control("ACCOUNT_WINDOW", control_name)
        if spec is None:
            return default
        raw = spec.fallback_id if use_fallback and spec.fallback_id else spec.automation_id
        try:
            return int(raw) if raw else default
        except ValueError:
            return default

    def _sweep_popups_with_dialogs(
        self,
        pid: int,
        *,
        allow_expected_confirm: bool = False,
        exclude_hwnds: set[int] | None = None,
    ) -> tuple[list[DialogObservation], list[PopupDecision]]:
        dialogs = collect_dialogs(pid, self.ui_map, exclude_hwnds=exclude_hwnds)
        if not dialogs:
            return [], []
        return dialogs, self.popup_guard.sweep(dialogs, allow_expected_confirm=allow_expected_confirm)

    def _sweep_popups(
        self,
        pid: int,
        *,
        allow_expected_confirm: bool = False,
        exclude_hwnds: set[int] | None = None,
    ) -> list[PopupDecision]:
        _dialogs, decisions = self._sweep_popups_with_dialogs(
            pid,
            allow_expected_confirm=allow_expected_confirm,
            exclude_hwnds=exclude_hwnds,
        )
        return decisions

    def _prepare(self) -> tuple[int, int, AccountSnapshot]:
        info = verify_simulation_process(self.pid, expected_account=self.expected_account)
        dialogs, decisions = self._sweep_popups_with_dialogs(info.pid, allow_expected_confirm=False)
        blocking = self.popup_guard.has_execution_blocker(dialogs, decisions)
        if blocking is not None:
            raise WH6SafetyError(blocking.reason)

        acct_hwnd = ensure_account_window(info.pid, open_if_missing=True)
        restore_and_focus(acct_hwnd)
        ensure_english_ime(acct_hwnd)
        snap = read_account_snapshot(
            info.pid,
            account_hwnd=acct_hwnd,
            expected_account=self.expected_account,
        )
        if snap.positions is None:
            try:
                self.ui_router.navigate_to(
                    "ACCOUNT_WINDOW:TAB_POSITIONS",
                    observe_windows=lambda: collect_visible_windows(info.pid),
                    observe_dialogs=lambda: collect_dialogs(info.pid, self.ui_map),
                    execute_transition=lambda tr: execute_ui_transition(
                        info.pid, self.ui_map, tr, main_hwnd=info.main_hwnd
                    ),
                )
            except BridgeError as exc:
                raise WH6SafetyError(str(exc)) from exc
            snap = read_account_snapshot(
                info.pid,
                account_hwnd=acct_hwnd,
                expected_account=self.expected_account,
            )
        return info.pid, acct_hwnd, snap

    def _read_contract_edit_text(self, acct_hwnd: int) -> str | None:
        edit_aid = self._aid("contract_edit", 1001, use_fallback=True)
        edit_hwnd = _find_child_by_aid(acct_hwnd, edit_aid)
        if edit_hwnd is None:
            return None
        return _read_control_text(edit_hwnd)

    def _read_lots_edit_text(self, acct_hwnd: int) -> str | None:
        lots_aid = self._aid("lots_edit", 1976)
        edit_hwnd = _find_child_by_aid(acct_hwnd, lots_aid)
        if edit_hwnd is None:
            return None
        return _read_control_text(edit_hwnd)

    def _read_price_edit_text(self, acct_hwnd: int, price_mode: str) -> str | None:
        primary_aid = self._aid("price_edit", 3524)
        alt_aid = self._aid("price_edit_alt", 3431)
        if price_mode == "LIMIT":
            edit_hwnd = _visible_price_edit(acct_hwnd, primary_aid, alt_aid)
        else:
            edit_hwnd = _find_child_by_aid(acct_hwnd, primary_aid) or _visible_price_edit(
                acct_hwnd, primary_aid, alt_aid
            )
        if edit_hwnd is None:
            return None
        return _read_control_text(edit_hwnd)

    def set_contract(
        self,
        pid: int,
        acct_hwnd: int,
        contract: str,
        *,
        deadline: float | None = None,
    ) -> str:
        edit_aid = self._aid("contract_edit", 1001, use_fallback=True)
        edit_hwnd = _find_child_by_aid(acct_hwnd, edit_aid)
        if edit_hwnd is None:
            raise WH6SafetyError(f"未找到合约输入框 ({edit_aid})")
        pre_input = _read_control_text(edit_hwnd)
        pre = read_account_snapshot(
            pid,
            account_hwnd=acct_hwnd,
            expected_account=self.expected_account,
        )
        # Strict R03 check: BOTH the input edit box AND actual trading panel must match
        if pre_input.upper() == contract.upper() and (pre.current_contract or "").upper() == contract.upper():
            return pre.current_contract or contract

        ensure_english_ime(edit_hwnd)
        _set_text_fast(
            edit_hwnd,
            contract,
            press_enter=True,
            case_insensitive=True,
            pid=pid,
            account_hwnd=acct_hwnd,
        )
        wait_until = time.monotonic() + 2.5
        if deadline is not None:
            wait_until = min(wait_until, deadline)
        input_readback: str | None = None
        panel_readback: str | None = None
        while time.monotonic() < wait_until:
            time.sleep(0.2)
            txt = _read_control_text(edit_hwnd)
            input_readback = txt
            if txt.upper() == contract.upper():
                snap = read_account_snapshot(
                    pid,
                    account_hwnd=acct_hwnd,
                    expected_account=self.expected_account,
                )
                panel_readback = snap.current_contract
                # Strict verification: edit box text alone does NOT prove the trading panel switched.
                if panel_readback and panel_readback.upper() == contract.upper():
                    return panel_readback
        raise WH6SafetyError(f"合约切换校验失败: 期望 {contract}, 输入框={input_readback!r}, 面板={panel_readback!r}")

    def set_lots(self, acct_hwnd: int, lots: int, *, pid: int | None = None) -> None:
        if lots <= 0:
            raise WH6SafetyError(f"手数必须为正整数: {lots}")
        lots_aid = self._aid("lots_edit", 1976)
        edit_hwnd = _find_child_by_aid(acct_hwnd, lots_aid)
        if edit_hwnd is None:
            raise WH6SafetyError(f"未找到手数输入框 ({lots_aid})")
        if _read_control_text(edit_hwnd) == str(lots):
            return
        _set_text_fast(
            edit_hwnd,
            str(lots),
            press_enter=False,
            pid=pid,
            account_hwnd=acct_hwnd if pid is not None else None,
        )
        time.sleep(0.08)
        readback = _read_control_text(edit_hwnd)
        if readback != str(lots):
            raise WH6SafetyError(f"手数回读校验失败: 期望 {lots}, 实际 {readback!r}")

    def set_price_mode(
        self,
        pid: int,
        acct_hwnd: int,
        price_mode: str,
        *,
        deadline: float | None = None,
    ) -> None:
        label = _PRICE_MODE_LABELS.get(price_mode)
        if label is None:
            raise WH6SafetyError(f"不支持的出价模式: {price_mode}")
        price_aid = self._aid("price_edit", 3524)
        mode_edit = _find_child_by_aid(acct_hwnd, price_aid)
        if mode_edit is not None and win32gui.IsWindowVisible(mode_edit) and _read_control_text(mode_edit) == label:
            return
        btn_aid = self._aid("price_mode_btn", 2721)
        btn = _find_child_by_aid(acct_hwnd, btn_aid)
        if btn is None:
            raise WH6SafetyError(f"未找到出价方式按钮 ({btn_aid})")
        if not _ensure_input_focus(pid, acct_hwnd, btn):
            raise WH6SafetyError("点击出价方式按钮前焦点不在 WH6 窗口")
        wait_until = time.monotonic() + 1.5
        if deadline is not None:
            wait_until = min(wait_until, deadline)
        panel_hwnd = None
        while time.monotonic() < wait_until:
            panel_hwnd = _find_modal_dialog(pid, {acct_hwnd}, allow_empty_title=True)
            if panel_hwnd is not None:
                break
            time.sleep(0.05)
        if panel_hwnd is None:
            raise WH6SafetyError("未弹出出价方式选择面板")
        _, buttons = _read_dialog_texts(panel_hwnd)
        target_btn = buttons.get(label)
        if target_btn is None:
            _send_escape_if_focused(pid)
            raise WH6SafetyError(f"出价面板中未找到 {label!r}")
        _focus_child_by_click(target_btn)
        time.sleep(0.1)
        if mode_edit is not None and win32gui.IsWindowVisible(mode_edit):
            readback = _read_control_text(mode_edit)
            if readback != label:
                raise WH6SafetyError(f"出价方式回读校验失败: 期望 {label!r}, 实际 {readback!r}")

    def set_limit_price(self, acct_hwnd: int, price: str, *, pid: int | None = None) -> None:
        primary_aid = self._aid("price_edit", 3524)
        alt_aid = self._aid("price_edit_alt", 3431)
        edit_hwnd = _visible_price_edit(acct_hwnd, primary_aid, alt_aid)
        if edit_hwnd is None:
            raise WH6SafetyError(f"未找到出价输入框 ({alt_aid}/{primary_aid})")
        current = _read_control_text(edit_hwnd)
        if current in _PRICE_MODE_LABELS.values():
            if pid is not None and not _ensure_input_focus(pid, acct_hwnd, edit_hwnd):
                raise WH6SafetyError("切换限价输入前焦点不在 WH6 窗口")
            left, top, right, _ = win32gui.GetWindowRect(edit_hwnd)
            sx, sy = right + 10, top + 6
            eff_pid = pid
            if eff_pid is None:
                try:
                    eff_pid = win32process.GetWindowThreadProcessId(acct_hwnd)[1]
                except Exception:
                    eff_pid = 0
            if not eff_pid or not _is_point_inside_hwnd(sx, sy, acct_hwnd, eff_pid):
                raise WH6SafetyError("限价切换点击坐标被遮挡或不属于 WH6 账户窗口，已中止点击")
            win32api.SetCursorPos((sx, sy))
            win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, sx, sy, 0, 0)
            win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, sx, sy, 0, 0)
            time.sleep(0.12)
            edit_hwnd = _visible_price_edit(acct_hwnd, primary_aid, alt_aid) or edit_hwnd
        if _prices_equal(_read_control_text(edit_hwnd), price):
            return
        readback = ""
        for _ in range(2):
            _set_text_fast(
                edit_hwnd,
                price,
                press_enter=False,
                pid=pid,
                account_hwnd=acct_hwnd if pid is not None else None,
            )
            time.sleep(0.15)
            readback = _read_control_text(edit_hwnd)
            if _prices_equal(readback, price):
                return
            time.sleep(0.1)
            readback = _read_control_text(edit_hwnd)
            if _prices_equal(readback, price):
                return
        raise WH6SafetyError(f"价格回读校验失败: 期望 {price}, 实际 {readback!r}")

    def _read_and_verify_confirm_dialog(
        self,
        dialog_hwnd: int,
        intent: OrderIntent,
        *,
        deadline: float,
        max_render_wait: float = 0.25,
    ) -> tuple[list[str], dict[str, int], bool, OperationStep | None, str, ConfirmDialogFields]:
        """Read and verify an order confirm dialog immediately, retrying briefly only while controls render."""
        render_deadline = min(time.monotonic() + max_render_wait, deadline)
        while True:
            texts, buttons = _read_dialog_texts(dialog_hwnd)
            verified, mismatch_step, verify_detail, parsed = verify_confirm_dialog(texts, intent)
            if verified and buttons.get("确定") is not None:
                return texts, buttons, True, None, verify_detail, parsed
            still_rendering = (
                not texts
                or buttons.get("确定") is None
                or (mismatch_step == OperationStep.S02_CONTRACT and parsed.contract is None)
                or (mismatch_step == OperationStep.S03_QUANTITY and parsed.lots is None)
                or (
                    mismatch_step == OperationStep.S04_PRICE
                    and parsed.price_value is None
                    and parsed.price_mode is None
                )
                or (mismatch_step == OperationStep.S05_ACTION and (parsed.direction is None or parsed.offset is None))
            )
            if not still_rendering or time.monotonic() >= render_deadline:
                return texts, buttons, verified, mismatch_step, verify_detail, parsed
            time.sleep(0.02)

    def _read_and_verify_cancel_confirm_dialog(
        self,
        dialog_hwnd: int,
        contract_no: str,
        *,
        deadline: float | None = None,
        max_render_wait: float = 0.25,
    ) -> tuple[list[str], dict[str, int], bool, str]:
        """Read and verify a cancel confirm dialog immediately, retrying briefly only while controls render."""
        render_deadline = time.monotonic() + max_render_wait
        if deadline is not None:
            render_deadline = min(render_deadline, deadline)
        while True:
            texts, buttons = _read_dialog_texts(dialog_hwnd)
            cancel_ok, cancel_detail = verify_cancel_confirm_dialog(texts, contract_no)
            if cancel_ok and buttons.get("确定") is not None:
                return texts, buttons, True, cancel_detail
            still_rendering = not texts or buttons.get("确定") is None
            if not still_rendering or time.monotonic() >= render_deadline:
                return texts, buttons, cancel_ok, cancel_detail
            time.sleep(0.02)

    def reconcile_after_submit(
        self,
        pid: int,
        acct_hwnd: int,
        contract: str,
        before_orders: list[dict[str, str]],
        *,
        timeout: float = 3.0,
        intent: OrderIntent | None = None,
        baseline: dict[str, Any] | None = None,
    ) -> str:
        eff_baseline = baseline if baseline is not None else build_order_baseline(before_orders)
        last_transient_status: str | None = None
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            dialogs = collect_dialogs(pid, self.ui_map, exclude_hwnds={acct_hwnd})
            for dlg in dialogs:
                decs = self.popup_guard.sweep([dlg], allow_expected_confirm=False)
                dec = decs[0]
                if dec.category == PopupCategory.CRITICAL_ALERT:
                    # Dismiss alert box safely if possible so it does not block subsequent trades
                    btn = next((b for b in ("确定", "关闭") if b in dlg.buttons), None)
                    if btn:
                        dismiss_dialog(dlg, btn)
                    if _is_clear_local_pre_send_reject(dlg):
                        return f"REJECTED:{dec.reason}"
                    return f"UNKNOWN_ALERT:{dec.reason}"
                if dec.category == PopupCategory.UNKNOWN:
                    return f"UNKNOWN_POPUP:{dec.reason}"
            snap = read_account_snapshot(pid, account_hwnd=acct_hwnd)
            if snap.orders is not None:
                assigned_rows, excess_unassigned = _find_new_matching_rows(
                    snap.orders,
                    contract=contract,
                    baseline=eff_baseline,
                    intent=intent,
                )
                # 1) Unique newly assigned 合同号 matching contract/side/offset/lots
                if len(assigned_rows) == 1:
                    row = assigned_rows[0]
                    cno = (row.get("合同号") or "").strip()
                    st_txt = str(row.get("状态") or "").strip()
                    if parse_wh6_order_status(st_txt) == OrderStatus.REJECTED:
                        return f"REJECTED:{st_txt}:{row.get('状态说明', '')}".rstrip(":")
                    if cno:
                        return f"ORDER:{st_txt or 'UNKNOWN'}:{cno}"
                    return "UNKNOWN_NO_ORDER_ID"
                if len(assigned_rows) > 1:
                    return "UNKNOWN_AMBIGUOUS"
                # 2) Excess newly added rows without 合同号 (e.g. transient '已发' or immediate '废单')
                if len(excess_unassigned) == 1:
                    row = excess_unassigned[0]
                    st_txt = str(row.get("状态") or "").strip()
                    if parse_wh6_order_status(st_txt) == OrderStatus.REJECTED:
                        return f"REJECTED:{st_txt}:{row.get('状态说明', '')}".rstrip(":")
                    if st_txt:
                        last_transient_status = st_txt
                elif len(excess_unassigned) > 1:
                    return "UNKNOWN_AMBIGUOUS"
            time.sleep(0.25)
        if last_transient_status:
            return f"UNKNOWN_NO_ORDER_ID:{last_transient_status}"
        return "UNKNOWN_TIMEOUT"

    @staticmethod
    def _classify_submit_reconcile_result(
        ctx: OperationContext,
        reconciled: str,
        *,
        texts: list[str],
        contract_rb: str | None,
        baseline_ids: tuple[str, ...],
        success_reason: str,
        timeout_reason: str | None = None,
    ) -> ExecutionResult:
        """Unified S07/S08/S09 post-send result classification (FIX-R01)."""
        raw_reconciled = (reconciled or "").strip()
        if raw_reconciled.startswith("REJECTED:"):
            ctx.record_event(
                OperationStep.S09_RECONCILE,
                RecoveryAction.PAUSE_OR_RECONCILE,
                result=raw_reconciled,
                code="REJECTED",
            )
            return ExecutionResult(
                False,
                False,
                raw_reconciled,
                texts,
                contract_rb,
                raw_reconciled,
                definitely_not_sent=False,
                send_possible=True,
                baseline_order_ids=baseline_ids,
                diagnostic_events=tuple(ctx.events),
            )
        if raw_reconciled.startswith("ORDER:"):
            parts = raw_reconciled.split(":", 2)
            raw_status = parts[1].strip() if len(parts) >= 2 else ""
            order_id = parts[2].strip() if len(parts) >= 3 else ""
            parsed = parse_wh6_order_status(raw_status)
            if parsed == OrderStatus.REJECTED:
                rej_reason = f"REJECTED:{raw_status}"
                ctx.record_event(
                    OperationStep.S09_RECONCILE,
                    RecoveryAction.PAUSE_OR_RECONCILE,
                    result=raw_reconciled,
                    code="REJECTED",
                )
                return ExecutionResult(
                    False,
                    False,
                    rej_reason,
                    texts,
                    contract_rb,
                    raw_reconciled,
                    definitely_not_sent=False,
                    send_possible=True,
                    baseline_order_ids=baseline_ids,
                    diagnostic_events=tuple(ctx.events),
                )
            if order_id and parsed != OrderStatus.UNKNOWN:
                ctx.record_event(
                    OperationStep.S09_RECONCILE,
                    RecoveryAction.CONTINUE,
                    result=raw_reconciled,
                    code=success_reason,
                )
                return ExecutionResult(
                    True,
                    False,
                    success_reason,
                    texts,
                    contract_rb,
                    raw_reconciled,
                    definitely_not_sent=False,
                    send_possible=True,
                    baseline_order_ids=baseline_ids,
                    diagnostic_events=tuple(ctx.events),
                )
            unk_reason = "UNKNOWN_NO_ORDER_ID" if not order_id else f"UNKNOWN_STATUS:{raw_status}"
            ctx.record_event(
                OperationStep.S09_RECONCILE,
                RecoveryAction.PAUSE_OR_RECONCILE,
                result=raw_reconciled,
                code=unk_reason,
            )
            return ExecutionResult(
                False,
                False,
                unk_reason,
                texts,
                contract_rb,
                "UNKNOWN",
                definitely_not_sent=False,
                send_possible=True,
                baseline_order_ids=baseline_ids,
                diagnostic_events=tuple(ctx.events),
            )

        if raw_reconciled == "UNKNOWN_TIMEOUT" and timeout_reason:
            unk_reason = timeout_reason
        elif raw_reconciled.startswith("UNKNOWN"):
            unk_reason = raw_reconciled
        else:
            unk_reason = f"UNKNOWN:{raw_reconciled}" if raw_reconciled else "UNKNOWN"
        ctx.record_event(
            OperationStep.S09_RECONCILE,
            RecoveryAction.PAUSE_OR_RECONCILE,
            result=unk_reason,
            code="UNKNOWN",
        )
        return ExecutionResult(
            False,
            False,
            unk_reason,
            texts,
            contract_rb,
            "UNKNOWN",
            definitely_not_sent=False,
            send_possible=True,
            baseline_order_ids=baseline_ids,
            diagnostic_events=tuple(ctx.events),
        )

    def _check_no_new_order_after_cancel(
        self,
        pid: int,
        acct_hwnd: int,
        intent: OrderIntent,
        baseline: dict[str, Any],
    ) -> tuple[bool, str | None]:
        """Verify orders table shows zero new matching orders relative to S06 baseline.

        Returns ``(definitely_not_sent, reconciled_or_none)``.
        """
        try:
            snap_after = read_account_snapshot(pid, account_hwnd=acct_hwnd)
        except Exception:
            return False, "UNKNOWN"
        if snap_after.orders is None:
            return False, "UNKNOWN"
        assigned_rows, excess_unassigned = _find_new_matching_rows(
            snap_after.orders,
            contract=intent.contract,
            baseline=baseline,
            intent=intent,
        )
        if not assigned_rows and not excess_unassigned:
            return True, None
        if len(assigned_rows) == 1 and not excess_unassigned:
            row = assigned_rows[0]
            cno = (row.get("合同号") or "").strip()
            st_txt = str(row.get("状态") or "").strip()
            if parse_wh6_order_status(st_txt) == OrderStatus.REJECTED:
                return False, f"REJECTED:{st_txt}:{row.get('状态说明', '')}".rstrip(":")
            if cno:
                return False, f"ORDER:{st_txt or 'UNKNOWN'}:{cno}"
            return False, "UNKNOWN_NO_ORDER_ID"
        if not assigned_rows and len(excess_unassigned) == 1:
            row = excess_unassigned[0]
            st_txt = str(row.get("状态") or "").strip()
            if parse_wh6_order_status(st_txt) == OrderStatus.REJECTED:
                return False, f"REJECTED:{st_txt}:{row.get('状态说明', '')}".rstrip(":")
            return False, (f"UNKNOWN_NO_ORDER_ID:{st_txt}" if st_txt else "UNKNOWN_NO_ORDER_ID")
        return False, "UNKNOWN_AMBIGUOUS"

    def _target_button_aid(self, action: str) -> int:
        if action in {"SELL_CLOSE", "BUY_CLOSE"}:
            return self._aid("close_btn", 3520)
        if action == "BUY_OPEN":
            return self._aid("buy_open_btn", 2026)
        return self._aid("sell_open_btn", 2027)

    def _verify_all_s06(
        self,
        ctx: OperationContext,
        intent: OrderIntent,
    ) -> tuple[OperationStep | None, AccountSnapshot | None, int | None, str]:
        """Full S06 readback returning earliest failed step (or None when completely verified)."""
        if ctx.pid is None or not _is_window_usable(ctx.account_hwnd):
            return OperationStep.S01_PREPARE, None, None, "ACCOUNT_WINDOW_UNUSABLE"
        assert ctx.account_hwnd is not None

        dialogs, decisions = self._sweep_popups_with_dialogs(ctx.pid, allow_expected_confirm=False)
        blocking = self.popup_guard.has_execution_blocker(dialogs, decisions)
        if blocking is not None:
            raise WH6SafetyError(blocking.reason, send_possible=False)

        pre_submit_snap = read_account_snapshot(
            ctx.pid,
            account_hwnd=ctx.account_hwnd,
            expected_account=self.expected_account,
        )
        if pre_submit_snap.positions is None or pre_submit_snap.orders is None:
            return OperationStep.S01_PREPARE, pre_submit_snap, None, "SNAPSHOT_TABLES_UNREADABLE"

        # 1) Contract: BOTH edit box AND trading panel must match
        contract_edit_txt = self._read_contract_edit_text(ctx.account_hwnd)
        panel_contract = (pre_submit_snap.current_contract or "").strip()
        if (
            contract_edit_txt is None
            or contract_edit_txt.upper() != intent.contract.upper()
            or panel_contract.upper() != intent.contract.upper()
        ):
            return (
                OperationStep.S02_CONTRACT,
                pre_submit_snap,
                None,
                f"CONTRACT_DRIFT:edit={contract_edit_txt!r},panel={panel_contract!r}",
            )

        # 2) Lots: exact integer match
        lots_txt = self._read_lots_edit_text(ctx.account_hwnd)
        if lots_txt != str(intent.lots):
            return (
                OperationStep.S03_QUANTITY,
                pre_submit_snap,
                None,
                f"LOTS_DRIFT:expected={intent.lots},actual={lots_txt!r}",
            )

        # 3) Price / price mode: exact match
        price_txt = self._read_price_edit_text(ctx.account_hwnd, intent.price_mode)
        if intent.price_mode == "LIMIT":
            if not _prices_equal(price_txt, intent.price):
                return (
                    OperationStep.S04_PRICE,
                    pre_submit_snap,
                    None,
                    f"PRICE_DRIFT:expected={intent.price!r},actual={price_txt!r}",
                )
        else:
            exp_label = _PRICE_MODE_LABELS.get(intent.price_mode)
            if price_txt != exp_label:
                return (
                    OperationStep.S04_PRICE,
                    pre_submit_snap,
                    None,
                    f"PRICE_MODE_DRIFT:expected={exp_label!r},actual={price_txt!r}",
                )

        # 4) Action button + position & selected-row verification for close (FIX-R05 / AUD-08 / R17)
        if intent.action in {"SELL_CLOSE", "BUY_CLOSE"}:
            target_dir = "多" if intent.action == "SELL_CLOSE" else "空"
            matched_rows = [
                r
                for r in pre_submit_snap.positions
                if (r.get("合约") or "").upper() == intent.contract.upper() and r.get("方向") == target_dir
            ]
            if not matched_rows:
                raise WH6SafetyError(f"未找到 {intent.contract} {target_dir} 仓，拒绝平仓", send_possible=False)
            if len(matched_rows) > 1:
                return (
                    OperationStep.S06_VERIFY,
                    pre_submit_snap,
                    None,
                    f"CLOSE_POSITION_AMBIGUOUS:{len(matched_rows)}",
                )
            pos_row = matched_rows[0]
            avail_raw = pos_row.get("可用")
            if avail_raw is None or not str(avail_raw).strip():
                return (
                    OperationStep.S06_VERIFY,
                    pre_submit_snap,
                    None,
                    "CLOSE_AVAILABLE_MISSING",
                )
            avail_qty = parse_wh6_nonneg_int(avail_raw)
            if avail_qty is None:
                return (
                    OperationStep.S06_VERIFY,
                    pre_submit_snap,
                    None,
                    f"CLOSE_AVAILABLE_INVALID:{avail_raw!r}",
                )
            if avail_qty < intent.lots:
                raise WH6SafetyError(
                    f"{intent.contract} {target_dir} 可平数量不足 (可用={avail_qty}, 需要={intent.lots})，拒绝平仓",
                    send_possible=False,
                )
            pos_table_aid = self._aid("positions_table", 2410)
            sel_pos = _read_selected_list_row(ctx.pid, ctx.account_hwnd, pos_table_aid)
            if sel_pos is None:
                return (
                    OperationStep.S05_ACTION,
                    pre_submit_snap,
                    None,
                    "CLOSE_SELECTED_ROW_UNREADABLE",
                )
            sel_contract = str(sel_pos.get("合约") or "").strip()
            sel_dir = str(sel_pos.get("方向") or "").strip()
            if sel_contract.upper() != intent.contract.upper() or sel_dir != target_dir:
                return (
                    OperationStep.S05_ACTION,
                    pre_submit_snap,
                    None,
                    f"CLOSE_SELECTED_ROW_DRIFT:actual={sel_contract!r}/{sel_dir!r}",
                )

        btn_aid = self._target_button_aid(intent.action)
        btn_hwnd = _find_child_by_aid(ctx.account_hwnd, btn_aid)
        if btn_hwnd is None:
            return OperationStep.S05_ACTION, pre_submit_snap, None, f"ACTION_BTN_MISSING:{btn_aid}"
        if win32gui.IsWindow(btn_hwnd) and not win32gui.IsWindowVisible(btn_hwnd):
            return OperationStep.S05_ACTION, pre_submit_snap, None, f"ACTION_BTN_HIDDEN:{btn_aid}"

        return None, pre_submit_snap, btn_hwnd, "VERIFIED"

    @staticmethod
    def _is_non_recoverable_pre_send_error(exc: Exception) -> bool:
        msg = str(exc)
        non_retryable_tokens = (
            "不支持的交易动作",
            "不支持的出价模式",
            "必须为正整数",
            "必须提供 price",
            "拒绝平仓",
            "不匹配",
            "Unknown popup",
            "Critical alert",
            "critical_trading_alert",
            "发送前状态落盘失败",
        )
        return any(tok in msg for tok in non_retryable_tokens)

    def _schedule_pre_send_recovery(
        self,
        ctx: OperationContext,
        failed_step: OperationStep,
        reason: str,
        *,
        force_restart: bool = False,
    ) -> tuple[bool, str]:
        """Apply bounded RETRY_STEP / RESTART before S07; returns (can_continue, stop_reason)."""
        if ctx.send_possible:
            ctx.record_event(
                failed_step, RecoveryAction.PAUSE_OR_RECONCILE, result=reason, code="POST_BOUNDARY_NO_RETRY"
            )
            return False, f"POST_BOUNDARY:{reason}"

        if time.monotonic() >= ctx.prepare_deadline:
            ctx.record_event(failed_step, RecoveryAction.PAUSE_OR_RECONCILE, result=reason, code="BUDGET_EXHAUSTED")
            return False, f"RECOVERY_BUDGET_EXHAUSTED:{failed_step.value}:{reason}"

        if not force_restart and failed_step != OperationStep.S01_PREPARE:
            used = ctx.step_retries.get(failed_step.value, 0)
            if used < self.max_step_retries:
                ctx.step_retries[failed_step.value] = used + 1
                # Invalidate downstream steps from failed_step onward
                if failed_step == OperationStep.S02_CONTRACT:
                    ctx.verified_fields.difference_update({"contract", "quantity", "price", "action"})
                elif failed_step == OperationStep.S03_QUANTITY:
                    ctx.verified_fields.difference_update({"quantity", "action"})
                elif failed_step == OperationStep.S04_PRICE:
                    ctx.verified_fields.difference_update({"price", "action"})
                elif failed_step == OperationStep.S05_ACTION:
                    ctx.verified_fields.discard("action")
                ctx.step = failed_step
                ctx.record_event(failed_step, RecoveryAction.RETRY_STEP, result=reason, code="RETRY_STEP")
                return True, ""

        if ctx.full_restarts < self.max_full_restarts:
            ctx.full_restarts += 1
            ctx.account_hwnd = None
            ctx.verified_fields.clear()
            ctx.step = OperationStep.S01_PREPARE
            ctx.record_event(failed_step, RecoveryAction.RESTART, result=reason, code="RESTART_S01")
            return True, ""

        ctx.record_event(failed_step, RecoveryAction.PAUSE_OR_RECONCILE, result=reason, code="RETRIES_EXHAUSTED")
        return False, f"RECOVERY_EXHAUSTED:{failed_step.value}:{reason}"

    def submit_order(
        self,
        intent: OrderIntent,
        *,
        before_send_boundary: Callable[[dict[str, Any]], None] | None = None,
        check_execution_allowed: Callable[[], tuple[bool, str]] | None = None,
        client_order_id: str = "",
    ) -> ExecutionResult:
        with self._lock:
            return self._submit_order_locked(
                intent,
                before_send_boundary=before_send_boundary,
                check_execution_allowed=check_execution_allowed,
                client_order_id=client_order_id,
            )

    def _submit_order_locked(
        self,
        intent: OrderIntent,
        *,
        before_send_boundary: Callable[[dict[str, Any]], None] | None = None,
        check_execution_allowed: Callable[[], tuple[bool, str]] | None = None,
        client_order_id: str = "",
    ) -> ExecutionResult:
        if intent.action not in _ACTION_EXPECTATIONS:
            raise WH6SafetyError(f"不支持的交易动作: {intent.action}")
        if intent.lots <= 0:
            raise WH6SafetyError(f"手数必须为正整数: {intent.lots}")
        if intent.price_mode == "LIMIT" and not intent.price:
            raise WH6SafetyError("LIMIT 模式必须提供 price")

        now_mono = time.monotonic()
        ctx = OperationContext(
            operation_id=client_order_id or f"op-{uuid4().hex[:10]}",
            intent=intent,
            started_at=now_mono,
            deadline=now_mono + self.operation_budget_seconds,
            reconcile_reserve_seconds=self.reconcile_reserve_seconds,
            pid=self.pid,
        )
        contract_rb: str | None = None
        last_snap: AccountSnapshot | None = None
        btn_hwnd: int | None = None
        pre_submit_snap: AccountSnapshot | None = None

        while True:
            # Policy re-authorization check before any pre-send step (R13)
            if not ctx.send_possible and check_execution_allowed is not None:
                allowed, deny_reason = check_execution_allowed()
                if not allowed:
                    ctx.record_event(
                        ctx.step, RecoveryAction.PAUSE_OR_RECONCILE, result=deny_reason, code="INTENT_EXPIRED"
                    )
                    return ExecutionResult(
                        False,
                        intent.dry_run,
                        f"INTENT_EXPIRED:{deny_reason}",
                        [],
                        contract_rb,
                        definitely_not_sent=True,
                        send_possible=False,
                        diagnostic_events=tuple(ctx.events),
                    )

            # --- S01..S06 bounded preparation & self-recovery ---
            if ctx.step == OperationStep.S01_PREPARE:
                if time.monotonic() >= ctx.prepare_deadline:
                    return ExecutionResult(
                        False,
                        intent.dry_run,
                        "RECOVERY_BUDGET_EXHAUSTED:S01_PREPARE",
                        [],
                        contract_rb,
                        definitely_not_sent=True,
                        send_possible=False,
                        diagnostic_events=tuple(ctx.events),
                    )
                try:
                    pid, acct_hwnd, snap = self._prepare()
                    if snap.positions is None:
                        raise WH6SafetyError("当前未处于持仓页，无法确认持仓与按钮映射")
                    ctx.pid = pid
                    ctx.account_hwnd = acct_hwnd
                    ctx.account_id = snap.process.masked_account
                    last_snap = snap
                    ctx.record_event(OperationStep.S01_PREPARE, RecoveryAction.CONTINUE, result="READY")
                    ctx.step = OperationStep.S02_CONTRACT
                except WH6SafetyError as exc:
                    if self._is_non_recoverable_pre_send_error(exc):
                        raise
                    ok_retry, stop_reason = self._schedule_pre_send_recovery(
                        ctx, OperationStep.S01_PREPARE, str(exc), force_restart=True
                    )
                    if not ok_retry:
                        return ExecutionResult(
                            False,
                            intent.dry_run,
                            stop_reason,
                            [],
                            contract_rb,
                            definitely_not_sent=True,
                            send_possible=False,
                            diagnostic_events=tuple(ctx.events),
                        )
                continue

            if ctx.step == OperationStep.S02_CONTRACT:
                assert ctx.pid is not None and ctx.account_hwnd is not None
                try:
                    if not _is_window_usable(ctx.account_hwnd):
                        raise WH6SafetyError("账户窗口句柄失效或已最小化")
                    cur_edit = self._read_contract_edit_text(ctx.account_hwnd)
                    cur_panel = (last_snap.current_contract or "") if last_snap is not None else ""
                    if (
                        cur_edit is not None
                        and cur_edit.upper() == intent.contract.upper()
                        and cur_panel.upper() == intent.contract.upper()
                    ):
                        contract_rb = cur_panel
                        ctx.verified_fields.add("contract")
                        ctx.record_event(
                            OperationStep.S02_CONTRACT,
                            RecoveryAction.CONTINUE,
                            expected=intent.contract,
                            actual=contract_rb,
                            result="ALREADY_MATCHED",
                        )
                    else:
                        contract_rb = self.set_contract(
                            ctx.pid,
                            ctx.account_hwnd,
                            intent.contract,
                            deadline=ctx.prepare_deadline,
                        )
                        ctx.verified_fields.add("contract")
                        # Switching contract can auto-reset lots/price -> invalidate downstream
                        ctx.verified_fields.difference_update({"quantity", "price", "action"})
                        ctx.record_event(
                            OperationStep.S02_CONTRACT,
                            RecoveryAction.CONTINUE,
                            expected=intent.contract,
                            actual=contract_rb,
                            result="SET_OK",
                        )
                    ctx.step = OperationStep.S03_QUANTITY
                except WH6SafetyError as exc:
                    if self._is_non_recoverable_pre_send_error(exc):
                        raise
                    force_restart = not _is_window_usable(ctx.account_hwnd)
                    ok_retry, stop_reason = self._schedule_pre_send_recovery(
                        ctx, OperationStep.S02_CONTRACT, str(exc), force_restart=force_restart
                    )
                    if not ok_retry:
                        return ExecutionResult(
                            False,
                            intent.dry_run,
                            stop_reason,
                            [],
                            contract_rb,
                            definitely_not_sent=True,
                            send_possible=False,
                            diagnostic_events=tuple(ctx.events),
                        )
                continue

            if ctx.step == OperationStep.S03_QUANTITY:
                assert ctx.pid is not None and ctx.account_hwnd is not None
                try:
                    if not _is_window_usable(ctx.account_hwnd):
                        raise WH6SafetyError("账户窗口句柄失效或已最小化")
                    if self._read_lots_edit_text(ctx.account_hwnd) == str(intent.lots):
                        ctx.verified_fields.add("quantity")
                        ctx.record_event(
                            OperationStep.S03_QUANTITY,
                            RecoveryAction.CONTINUE,
                            expected=intent.lots,
                            actual=intent.lots,
                            result="ALREADY_MATCHED",
                        )
                    else:
                        self.set_lots(ctx.account_hwnd, intent.lots, pid=ctx.pid)
                        ctx.verified_fields.add("quantity")
                        ctx.record_event(
                            OperationStep.S03_QUANTITY,
                            RecoveryAction.CONTINUE,
                            expected=intent.lots,
                            actual=intent.lots,
                            result="SET_OK",
                        )
                    ctx.step = OperationStep.S04_PRICE
                except WH6SafetyError as exc:
                    if self._is_non_recoverable_pre_send_error(exc):
                        raise
                    force_restart = not _is_window_usable(ctx.account_hwnd)
                    ok_retry, stop_reason = self._schedule_pre_send_recovery(
                        ctx, OperationStep.S03_QUANTITY, str(exc), force_restart=force_restart
                    )
                    if not ok_retry:
                        return ExecutionResult(
                            False,
                            intent.dry_run,
                            stop_reason,
                            [],
                            contract_rb,
                            definitely_not_sent=True,
                            send_possible=False,
                            diagnostic_events=tuple(ctx.events),
                        )
                continue

            if ctx.step == OperationStep.S04_PRICE:
                assert ctx.pid is not None and ctx.account_hwnd is not None
                try:
                    if not _is_window_usable(ctx.account_hwnd):
                        raise WH6SafetyError("账户窗口句柄失效或已最小化")
                    cur_price = self._read_price_edit_text(ctx.account_hwnd, intent.price_mode)
                    if intent.price_mode == "LIMIT":
                        assert intent.price is not None
                        if _prices_equal(cur_price, intent.price):
                            ctx.verified_fields.add("price")
                            ctx.record_event(
                                OperationStep.S04_PRICE,
                                RecoveryAction.CONTINUE,
                                expected=intent.price,
                                actual=cur_price,
                                result="ALREADY_MATCHED",
                            )
                        else:
                            self.set_limit_price(ctx.account_hwnd, intent.price, pid=ctx.pid)
                            ctx.verified_fields.add("price")
                            ctx.record_event(
                                OperationStep.S04_PRICE,
                                RecoveryAction.CONTINUE,
                                expected=intent.price,
                                actual=intent.price,
                                result="SET_OK",
                            )
                    else:
                        exp_lbl = _PRICE_MODE_LABELS.get(intent.price_mode)
                        if cur_price == exp_lbl:
                            ctx.verified_fields.add("price")
                            ctx.record_event(
                                OperationStep.S04_PRICE,
                                RecoveryAction.CONTINUE,
                                expected=exp_lbl,
                                actual=cur_price,
                                result="ALREADY_MATCHED",
                            )
                        else:
                            self.set_price_mode(
                                ctx.pid,
                                ctx.account_hwnd,
                                intent.price_mode,
                                deadline=ctx.prepare_deadline,
                            )
                            ctx.verified_fields.add("price")
                            ctx.record_event(
                                OperationStep.S04_PRICE,
                                RecoveryAction.CONTINUE,
                                expected=exp_lbl,
                                actual=exp_lbl,
                                result="SET_OK",
                            )
                    ctx.step = OperationStep.S05_ACTION
                except WH6SafetyError as exc:
                    if self._is_non_recoverable_pre_send_error(exc):
                        raise
                    force_restart = not _is_window_usable(ctx.account_hwnd)
                    ok_retry, stop_reason = self._schedule_pre_send_recovery(
                        ctx, OperationStep.S04_PRICE, str(exc), force_restart=force_restart
                    )
                    if not ok_retry:
                        return ExecutionResult(
                            False,
                            intent.dry_run,
                            stop_reason,
                            [],
                            contract_rb,
                            definitely_not_sent=True,
                            send_possible=False,
                            diagnostic_events=tuple(ctx.events),
                        )
                continue

            if ctx.step == OperationStep.S05_ACTION:
                assert ctx.pid is not None and ctx.account_hwnd is not None
                try:
                    if not _is_window_usable(ctx.account_hwnd):
                        raise WH6SafetyError("账户窗口句柄失效或已最小化")
                    if intent.action in {"SELL_CLOSE", "BUY_CLOSE"}:
                        snap_pos = read_account_snapshot(
                            ctx.pid,
                            account_hwnd=ctx.account_hwnd,
                            expected_account=self.expected_account,
                        )
                        if snap_pos.positions is None:
                            raise WH6SafetyError("平仓前持仓表不可读")
                        target_dir = "多" if intent.action == "SELL_CLOSE" else "空"
                        has_pos = any(
                            (r.get("合约") or "").upper() == intent.contract.upper() and r.get("方向") == target_dir
                            for r in snap_pos.positions
                        )
                        if not has_pos:
                            raise WH6SafetyError(f"未找到 {intent.contract} {target_dir} 仓，拒绝平仓")
                        pos_table_aid = self._aid("positions_table", 2410)
                        cur_sel = _read_selected_list_row(ctx.pid, ctx.account_hwnd, pos_table_aid)
                        already_selected = bool(
                            cur_sel is not None
                            and (cur_sel.get("合约") or "").upper() == intent.contract.upper()
                            and cur_sel.get("方向") == target_dir
                        )
                        if not already_selected:
                            if not _select_list_row(
                                ctx.pid,
                                ctx.account_hwnd,
                                pos_table_aid,
                                lambda r, _td=target_dir: (
                                    (r.get("合约") or "").upper() == intent.contract.upper() and r.get("方向") == _td
                                ),
                            ):
                                raise WH6SafetyError(f"无法在持仓表中选中 {intent.contract} {target_dir} 行")
                    button_aid = self._target_button_aid(intent.action)
                    found_btn = _find_child_by_aid(ctx.account_hwnd, button_aid)
                    if found_btn is None:
                        raise WH6SafetyError(f"未找到交易按钮 ({button_aid})")
                    btn_hwnd = found_btn
                    ctx.verified_fields.add("action")
                    ctx.record_event(
                        OperationStep.S05_ACTION,
                        RecoveryAction.CONTINUE,
                        expected=intent.action,
                        actual=str(button_aid),
                        result="READY",
                    )
                    ctx.step = OperationStep.S06_VERIFY
                except WH6SafetyError as exc:
                    if self._is_non_recoverable_pre_send_error(exc):
                        raise
                    force_restart = not _is_window_usable(ctx.account_hwnd)
                    ok_retry, stop_reason = self._schedule_pre_send_recovery(
                        ctx, OperationStep.S05_ACTION, str(exc), force_restart=force_restart
                    )
                    if not ok_retry:
                        return ExecutionResult(
                            False,
                            intent.dry_run,
                            stop_reason,
                            [],
                            contract_rb,
                            definitely_not_sent=True,
                            send_possible=False,
                            diagnostic_events=tuple(ctx.events),
                        )
                continue

            if ctx.step == OperationStep.S06_VERIFY:
                assert ctx.pid is not None and ctx.account_hwnd is not None
                failed_step, snap_s06, verified_btn, verify_reason = self._verify_all_s06(ctx, intent)
                if failed_step is not None:
                    last_snap = snap_s06
                    force_restart = failed_step == OperationStep.S01_PREPARE
                    ok_retry, stop_reason = self._schedule_pre_send_recovery(
                        ctx, failed_step, verify_reason, force_restart=force_restart
                    )
                    if not ok_retry:
                        return ExecutionResult(
                            False,
                            intent.dry_run,
                            stop_reason,
                            [],
                            contract_rb,
                            definitely_not_sent=True,
                            send_possible=False,
                            diagnostic_events=tuple(ctx.events),
                        )
                    continue

                assert snap_s06 is not None and snap_s06.orders is not None and verified_btn is not None
                pre_submit_snap = snap_s06
                btn_hwnd = verified_btn
                contract_rb = snap_s06.current_contract or contract_rb

                # Restore window focus before final permission check & send-boundary persistence
                # so no extra focus-switch delay sits between SEND_POSSIBLE persistence and the click.
                if not intent.dry_run and not _foreground_belongs_to_pid(ctx.pid):
                    try:
                        restore_and_focus(ctx.account_hwnd)
                        time.sleep(0.05)
                    except Exception:
                        pass

                # Re-verify execution permission immediately before crossing S07 (R13)
                if check_execution_allowed is not None:
                    allowed, deny_reason = check_execution_allowed()
                    if not allowed:
                        ctx.record_event(
                            OperationStep.S06_VERIFY,
                            RecoveryAction.PAUSE_OR_RECONCILE,
                            result=deny_reason,
                            code="INTENT_EXPIRED",
                        )
                        return ExecutionResult(
                            False,
                            intent.dry_run,
                            f"INTENT_EXPIRED:{deny_reason}",
                            [],
                            contract_rb,
                            definitely_not_sent=True,
                            send_possible=False,
                            diagnostic_events=tuple(ctx.events),
                        )

                # FIX-R04: dry_run terminates strictly BEFORE before_send_boundary and any trade button click
                if intent.dry_run:
                    ctx.record_event(
                        OperationStep.S06_VERIFY,
                        RecoveryAction.CONTINUE,
                        result="DRY_RUN_VERIFIED",
                        code="DRY_RUN_VERIFIED",
                    )
                    return ExecutionResult(
                        True,
                        True,
                        "DRY_RUN_VERIFIED",
                        [],
                        contract_rb,
                        definitely_not_sent=True,
                        send_possible=False,
                        diagnostic_events=tuple(ctx.events),
                    )

                # Capture tight S06 baseline (plus freshly read 2410 close qty projection)
                # and atomically persist SEND_POSSIBLE via Core callback without re-locking UI.
                baseline = build_order_baseline(pre_submit_snap.orders)
                if intent.action in {"SELL_CLOSE", "BUY_CLOSE"}:
                    s06_dir = "多" if intent.action == "SELL_CLOSE" else "空"
                    s06_rows = [
                        r
                        for r in pre_submit_snap.positions
                        if (r.get("合约") or "").upper() == intent.contract.upper() and r.get("方向") == s06_dir
                    ]
                    if len(s06_rows) == 1:
                        s06_total = parse_wh6_nonneg_int(s06_rows[0].get("总仓"))
                        s06_avail = parse_wh6_nonneg_int(s06_rows[0].get("可用"))
                        if s06_total is not None:
                            baseline["s06_pos_total_qty"] = s06_total
                        if s06_avail is not None:
                            baseline["s06_pos_available_qty"] = s06_avail
                ctx.baseline = baseline
                if before_send_boundary is not None:
                    before_send_boundary(baseline)

                ctx.record_event(OperationStep.S06_VERIFY, RecoveryAction.CONTINUE, result="ALL_FIELDS_VERIFIED")
                ctx.step = OperationStep.S07_CONFIRM
                # Fall through directly into S07!

            # --- S07_CONFIRM / S08_SUBMIT / S09_RECONCILE (Send Boundary Crossed) ---
            assert ctx.pid is not None and ctx.account_hwnd is not None
            assert btn_hwnd is not None and pre_submit_snap is not None and ctx.baseline is not None
            baseline = ctx.baseline
            baseline_ids = tuple(baseline["known_ids"])
            ctx.send_possible = True

            try:
                _focus_child_by_click(btn_hwnd)

                confirm_wait_start = time.monotonic()
                confirm_wait_until = min(confirm_wait_start + 2.0, ctx.deadline)
                next_order_probe = confirm_wait_start + 0.25
                dialog_hwnd = None
                early_reconciled: str | None = None
                while time.monotonic() < confirm_wait_until:
                    dialogs = collect_dialogs(ctx.pid, self.ui_map, exclude_hwnds={ctx.account_hwnd})
                    if dialogs:
                        decs = self.popup_guard.sweep(dialogs, allow_expected_confirm=True)
                        for dlg, dec in zip(dialogs, decs):
                            if dec.category == PopupCategory.EXPECTED_CONFIRM:
                                dialog_hwnd = dlg.hwnd
                                break
                            if dec.category == PopupCategory.CRITICAL_ALERT:
                                btn = next((b for b in ("确定", "关闭") if b in dlg.buttons), None)
                                if btn:
                                    dismiss_dialog(dlg, btn)
                                no_new, found_status = self._check_no_new_order_after_cancel(
                                    ctx.pid, ctx.account_hwnd, intent, baseline
                                )
                                if no_new and _is_clear_local_pre_send_reject(dlg):
                                    ctx.record_event(
                                        OperationStep.S07_CONFIRM,
                                        RecoveryAction.PAUSE_OR_RECONCILE,
                                        result=dec.reason,
                                        code="PRE_SEND_REJECTED",
                                    )
                                    return ExecutionResult(
                                        False,
                                        False,
                                        f"PRE_SEND_REJECTED:{dec.reason}",
                                        list(dlg.body_texts),
                                        contract_rb,
                                        definitely_not_sent=True,
                                        send_possible=True,
                                        baseline_order_ids=baseline_ids,
                                        diagnostic_events=tuple(ctx.events),
                                    )
                                if no_new:
                                    # Ambiguous/network/disconnect alert after crossing send boundary:
                                    # NEVER fabricate definitely_not_sent=True; keep UNKNOWN for Core reconciliation.
                                    ctx.record_event(
                                        OperationStep.S07_CONFIRM,
                                        RecoveryAction.PAUSE_OR_RECONCILE,
                                        result=dec.reason,
                                        code="UNKNOWN_ALERT_POST_SEND",
                                    )
                                    return ExecutionResult(
                                        False,
                                        False,
                                        f"UNKNOWN_ALERT:{dec.reason}",
                                        list(dlg.body_texts),
                                        contract_rb,
                                        definitely_not_sent=False,
                                        send_possible=True,
                                        baseline_order_ids=baseline_ids,
                                        diagnostic_events=tuple(ctx.events),
                                    )
                                return self._classify_submit_reconcile_result(
                                    ctx,
                                    found_status or "UNKNOWN",
                                    texts=list(dlg.body_texts),
                                    contract_rb=contract_rb,
                                    baseline_ids=baseline_ids,
                                    success_reason="CONFIRMED_NO_DIALOG",
                                )
                            if dec.category == PopupCategory.UNKNOWN:
                                ctx.record_event(
                                    OperationStep.S07_CONFIRM,
                                    RecoveryAction.PAUSE_OR_RECONCILE,
                                    result=dec.reason,
                                    code="UNKNOWN_POPUP",
                                )
                                return self._classify_submit_reconcile_result(
                                    ctx,
                                    f"UNKNOWN_POPUP:{dec.reason}",
                                    texts=list(dlg.body_texts),
                                    contract_rb=contract_rb,
                                    baseline_ids=baseline_ids,
                                    success_reason="CONFIRMED_NO_DIALOG",
                                )
                        if dialog_hwnd is not None:
                            break
                    # Fast path when user disabled WH6 confirm dialogs ("不再提示"):
                    # probe orders table after a short grace period instead of waiting full 2.0s.
                    now_mono = time.monotonic()
                    if now_mono >= next_order_probe:
                        next_order_probe = now_mono + 0.20
                        try:
                            probe_snap = read_account_snapshot(
                                ctx.pid,
                                account_hwnd=ctx.account_hwnd,
                                expected_account=self.expected_account,
                            )
                        except Exception:
                            probe_snap = None
                        if probe_snap is not None and probe_snap.orders is not None:
                            assigned_rows, _excess = _find_new_matching_rows(
                                probe_snap.orders,
                                contract=intent.contract,
                                baseline=baseline,
                                intent=intent,
                            )
                            if len(assigned_rows) == 1:
                                row = assigned_rows[0]
                                cno = (row.get("合同号") or "").strip()
                                st_txt = str(row.get("状态") or "").strip()
                                if parse_wh6_order_status(st_txt) == OrderStatus.REJECTED:
                                    early_reconciled = f"REJECTED:{st_txt}:{row.get('状态说明', '')}".rstrip(":")
                                    break
                                if cno:
                                    early_reconciled = f"ORDER:{st_txt or 'UNKNOWN'}:{cno}"
                                    break
                    time.sleep(0.015)

                if early_reconciled is not None:
                    ctx.step = OperationStep.S09_RECONCILE
                    return self._classify_submit_reconcile_result(
                        ctx,
                        early_reconciled,
                        texts=[],
                        contract_rb=contract_rb,
                        baseline_ids=baseline_ids,
                        success_reason="CONFIRMED_NO_DIALOG",
                    )

                if dialog_hwnd is None:
                    # Missing confirm dialog is NOT proof of not-sent -> reconcile against S06 baseline (R10/R11/FIX-R01)
                    ctx.step = OperationStep.S09_RECONCILE
                    reconcile_timeout = max(1.5, min(3.0, ctx.remaining_seconds()))
                    reconciled = self.reconcile_after_submit(
                        ctx.pid,
                        ctx.account_hwnd,
                        intent.contract,
                        pre_submit_snap.orders or [],
                        timeout=reconcile_timeout,
                        intent=intent,
                        baseline=baseline,
                    )
                    return self._classify_submit_reconcile_result(
                        ctx,
                        reconciled,
                        texts=[],
                        contract_rb=contract_rb,
                        baseline_ids=baseline_ids,
                        success_reason="CONFIRMED_NO_DIALOG",
                        timeout_reason="UNKNOWN_NO_CONFIRM_DIALOG",
                    )

                texts, buttons, verified, _mismatch_step, verify_detail, _parsed = self._read_and_verify_confirm_dialog(
                    dialog_hwnd,
                    intent,
                    deadline=ctx.deadline,
                )

                # Re-check account identity immediately before confirming
                if verified:
                    verify_simulation_process(ctx.pid, expected_account=self.expected_account)

                cancel_hwnd = buttons.get("取消")
                confirm_hwnd = buttons.get("确定")
                if not verified or confirm_hwnd is None:
                    if cancel_hwnd:
                        _click_hwnd(cancel_hwnd)
                    else:
                        _send_escape_if_focused(ctx.pid)
                    close_deadline = time.monotonic() + 0.8
                    dialog_closed = False
                    while time.monotonic() < close_deadline:
                        if not win32gui.IsWindow(dialog_hwnd) or not win32gui.IsWindowVisible(dialog_hwnd):
                            dialog_closed = True
                            break
                        time.sleep(0.05)
                    reason = f"DIALOG_MISMATCH:{verify_detail}" if not verified else "NO_CONFIRM_BTN"
                    no_new, found_status = self._check_no_new_order_after_cancel(
                        ctx.pid, ctx.account_hwnd, intent, baseline
                    )
                    if dialog_closed and no_new:
                        # FIX-R01: Whitelist #1 satisfied -> return to Core without clearing send_possible
                        # or retrying old intent inside Executor.
                        ctx.record_event(
                            OperationStep.S07_CONFIRM,
                            RecoveryAction.PAUSE_OR_RECONCILE,
                            result=reason,
                            code="NOT_SENT_CONFIRMED",
                        )
                        return ExecutionResult(
                            False,
                            False,
                            reason,
                            texts,
                            contract_rb,
                            definitely_not_sent=True,
                            send_possible=True,
                            baseline_order_ids=baseline_ids,
                            diagnostic_events=tuple(ctx.events),
                        )
                    if (
                        dialog_closed
                        and found_status
                        and (found_status.startswith("ORDER:") or found_status.startswith("REJECTED:"))
                    ):
                        return self._classify_submit_reconcile_result(
                            ctx,
                            found_status,
                            texts=texts,
                            contract_rb=contract_rb,
                            baseline_ids=baseline_ids,
                            success_reason="CONFIRMED_AFTER_CANCEL_CHECK",
                        )
                    ctx.record_event(
                        OperationStep.S07_CONFIRM,
                        RecoveryAction.PAUSE_OR_RECONCILE,
                        result=found_status or reason,
                        code="CANCEL_UNVERIFIED",
                    )
                    return ExecutionResult(
                        False,
                        False,
                        found_status or f"UNKNOWN_CANCEL_UNVERIFIED:{reason}",
                        texts,
                        contract_rb,
                        "UNKNOWN",
                        definitely_not_sent=False,
                        send_possible=True,
                        baseline_order_ids=baseline_ids,
                        diagnostic_events=tuple(ctx.events),
                    )

                # --- S08_SUBMIT: Click confirm button AT MOST ONCE ---
                ctx.step = OperationStep.S08_SUBMIT
                _click_hwnd(confirm_hwnd)
                ctx.record_event(OperationStep.S08_SUBMIT, RecoveryAction.CONTINUE, result="CONFIRM_CLICKED")

                # --- S09_RECONCILE: Poll within remaining single deadline ---
                ctx.step = OperationStep.S09_RECONCILE
                reconcile_timeout = max(1.5, min(3.0, ctx.remaining_seconds()))
                reconciled = self.reconcile_after_submit(
                    ctx.pid,
                    ctx.account_hwnd,
                    intent.contract,
                    pre_submit_snap.orders or [],
                    timeout=reconcile_timeout,
                    intent=intent,
                    baseline=baseline,
                )
                return self._classify_submit_reconcile_result(
                    ctx,
                    reconciled,
                    texts=texts,
                    contract_rb=contract_rb,
                    baseline_ids=baseline_ids,
                    success_reason="CONFIRMED",
                )
            except WH6SafetyError as exc:
                raise WH6SafetyError(str(exc), send_possible=True) from exc
            except Exception as exc:
                raise WH6SafetyError(f"越过发送边界后执行异常: {exc}", send_possible=True) from exc

    def cancel_order(
        self,
        contract_no: str,
        *,
        dry_run: bool = False,
        before_cancel_boundary: Callable[[], None] | None = None,
        check_execution_allowed: Callable[[], tuple[bool, str]] | None = None,
    ) -> ExecutionResult:
        with self._lock:
            return self._cancel_order_locked(
                contract_no,
                dry_run=dry_run,
                before_cancel_boundary=before_cancel_boundary,
                check_execution_allowed=check_execution_allowed,
            )

    @staticmethod
    def _parse_row_filled_qty(row: dict[str, Any] | None) -> int | None:
        return parse_row_filled_qty(row)

    def _reconcile_cancel_status(
        self,
        pid: int,
        acct_hwnd: int,
        contract_no: str,
        *,
        texts: list[str],
        dry_run: bool,
        timeout: float = 1.5,
    ) -> ExecutionResult:
        """Poll WH6 orders table to confirm terminal cancel/fill state instead of trusting dialog click."""
        deadline = time.monotonic() + timeout
        last_status = ""
        last_filled: int | None = None
        saw_target_row = False
        target_no = contract_no.strip()
        while True:
            dialogs = collect_dialogs(pid, self.ui_map, exclude_hwnds={acct_hwnd})
            if dialogs:
                decs = self.popup_guard.sweep(dialogs, allow_expected_confirm=False)
                for dlg, dec in zip(dialogs, decs):
                    if dec.category == PopupCategory.CRITICAL_ALERT:
                        btn = next((b for b in ("确定", "关闭") if b in dlg.buttons), None)
                        if btn:
                            dismiss_dialog(dlg, btn)
                        return ExecutionResult(
                            False,
                            dry_run,
                            f"CANCEL_REJECTED:{dec.reason}",
                            list(texts) + list(dlg.body_texts),
                            reconciled_status=last_status or None,
                            filled_quantity=last_filled,
                            send_possible=True,
                        )
                    if dec.category == PopupCategory.UNKNOWN:
                        return ExecutionResult(
                            False,
                            dry_run,
                            f"UNKNOWN_POPUP:{dec.reason}",
                            list(texts) + list(dlg.body_texts),
                            reconciled_status=last_status or None,
                            filled_quantity=last_filled,
                            definitely_not_sent=False,
                            send_possible=True,
                        )

            snap_after = read_account_snapshot(pid, account_hwnd=acct_hwnd)
            if snap_after.orders is not None:
                row_after = next(
                    (r for r in snap_after.orders if (r.get("合同号") or "").strip() == target_no),
                    None,
                )
                if row_after is not None:
                    saw_target_row = True
                status_after = str((row_after or {}).get("状态") or "").strip()
                filled_qty = self._parse_row_filled_qty(row_after)
                if status_after:
                    last_status = status_after
                if filled_qty is not None:
                    last_filled = filled_qty

                parsed_status = parse_wh6_order_status(status_after)
                if parsed_status == OrderStatus.CANCELED:
                    return ExecutionResult(
                        True,
                        dry_run,
                        "CANCELED",
                        texts,
                        reconciled_status=status_after,
                        filled_quantity=last_filled,
                        send_possible=True,
                    )
                if parsed_status == OrderStatus.FILLED:
                    return ExecutionResult(
                        False,
                        dry_run,
                        f"FILLED:{status_after}",
                        texts,
                        reconciled_status=status_after,
                        filled_quantity=last_filled,
                        send_possible=True,
                    )
                if parsed_status == OrderStatus.REJECTED:
                    return ExecutionResult(
                        False,
                        dry_run,
                        f"CANCEL_REJECTED:{status_after}",
                        texts,
                        reconciled_status=status_after,
                        filled_quantity=last_filled,
                        send_possible=True,
                    )

            if time.monotonic() >= deadline:
                if not saw_target_row:
                    return ExecutionResult(
                        False,
                        dry_run,
                        "UNKNOWN_CANCEL_ROW_UNREADABLE",
                        texts,
                        reconciled_status=None,
                        filled_quantity=last_filled,
                        definitely_not_sent=False,
                        send_possible=True,
                    )
                return ExecutionResult(
                    False,
                    dry_run,
                    "CANCEL_REQUESTED",
                    texts,
                    reconciled_status=last_status or None,
                    filled_quantity=last_filled,
                    definitely_not_sent=False,
                    send_possible=True,
                )
            time.sleep(0.15)

    def _cancel_order_locked(
        self,
        contract_no: str,
        *,
        dry_run: bool = False,
        before_cancel_boundary: Callable[[], None] | None = None,
        check_execution_allowed: Callable[[], tuple[bool, str]] | None = None,
    ) -> ExecutionResult:
        if check_execution_allowed is not None:
            allowed, deny_reason = check_execution_allowed()
            if not allowed:
                return ExecutionResult(
                    False,
                    dry_run,
                    f"INTENT_EXPIRED:{deny_reason}",
                    [],
                    definitely_not_sent=True,
                    send_possible=False,
                )

        pid, acct_hwnd, snap_pre = self._prepare()
        target_no = contract_no.strip()

        # Check current actual order status FIRST: if already terminal, return real state without clicking (R14)
        pre_row = next(
            (r for r in (snap_pre.orders or []) if (r.get("合同号") or "").strip() == target_no),
            None,
        )
        if pre_row is not None:
            pre_status_txt = str(pre_row.get("状态") or "").strip()
            pre_filled = self._parse_row_filled_qty(pre_row)
            pre_parsed = parse_wh6_order_status(pre_status_txt)
            if pre_parsed == OrderStatus.CANCELED:
                return ExecutionResult(
                    True,
                    dry_run,
                    "CANCELED",
                    [],
                    reconciled_status=pre_status_txt,
                    filled_quantity=pre_filled,
                    definitely_not_sent=True,
                )
            if pre_parsed == OrderStatus.FILLED:
                return ExecutionResult(
                    False,
                    dry_run,
                    f"FILLED:{pre_status_txt}",
                    [],
                    reconciled_status=pre_status_txt,
                    filled_quantity=pre_filled,
                    definitely_not_sent=True,
                )
            if pre_parsed == OrderStatus.REJECTED:
                return ExecutionResult(
                    False,
                    dry_run,
                    f"CANCEL_REJECTED:{pre_status_txt}",
                    [],
                    reconciled_status=pre_status_txt,
                    filled_quantity=pre_filled,
                    definitely_not_sent=True,
                )

        ord_table_aid = self._aid("orders_table", 2411)
        # Select target order row and strictly re-verify selected 合同号 right before clicking cancel_btn (R14/FIX-R02)
        selected_verified = False
        last_sel_reason = "UNREADABLE"
        for _attempt in range(self.max_step_retries + 1):
            if check_execution_allowed is not None:
                allowed, deny_reason = check_execution_allowed()
                if not allowed:
                    return ExecutionResult(
                        False,
                        dry_run,
                        f"INTENT_EXPIRED:{deny_reason}",
                        [],
                        definitely_not_sent=True,
                        send_possible=False,
                    )
            if not _select_list_row(
                pid,
                acct_hwnd,
                ord_table_aid,
                lambda r: (r.get("合同号") or "").strip() == target_no,
            ):
                return ExecutionResult(
                    False,
                    dry_run,
                    f"未在委托表中找到合同号 {contract_no}",
                    [],
                    definitely_not_sent=True,
                    send_possible=False,
                )
            sel_row = _read_selected_list_row(pid, acct_hwnd, ord_table_aid)
            if sel_row is None:
                # FIX-R02: unreadable selection MUST NOT pass as verified -> retry then abort safely
                last_sel_reason = "选中行不可读"
                continue
            sel_no = str(sel_row.get("合同号") or "").strip()
            if sel_no == target_no:
                selected_verified = True
                break
            last_sel_reason = f"选中行合同号={sel_no!r}"
        if not selected_verified:
            return ExecutionResult(
                False,
                dry_run,
                f"撤单目标行复核失败（期望 {target_no}，实际 {last_sel_reason}），已中止撤单",
                [],
                definitely_not_sent=True,
                send_possible=False,
            )

        cancel_aid = self._aid("cancel_btn", 1994)
        btn_hwnd = _find_child_by_aid(acct_hwnd, cancel_aid)
        if btn_hwnd is None:
            raise WH6SafetyError(f"未找到撤单按钮 ({cancel_aid})", send_possible=False)

        # Re-verify execution permission immediately before crossing cancel send boundary (FIX-R03)
        if check_execution_allowed is not None:
            allowed, deny_reason = check_execution_allowed()
            if not allowed:
                return ExecutionResult(
                    False,
                    dry_run,
                    f"INTENT_EXPIRED:{deny_reason}",
                    [],
                    definitely_not_sent=True,
                    send_possible=False,
                )

        # FIX-R04: dry_run terminates strictly BEFORE before_cancel_boundary and any cancel click
        if dry_run:
            return ExecutionResult(
                True,
                True,
                "DRY_RUN_VERIFIED",
                [],
                definitely_not_sent=True,
                send_possible=False,
            )

        # Synchronously persist cancel responsibility BEFORE crossing boundary (FIX-R02)
        if before_cancel_boundary is not None:
            before_cancel_boundary()

        # --- Crossing cancel send boundary ---
        try:
            _click_hwnd(btn_hwnd)

            deadline = time.monotonic() + 2.0
            dialog_hwnd = None
            while time.monotonic() < deadline:
                dialogs = collect_dialogs(pid, self.ui_map, exclude_hwnds={acct_hwnd})
                if dialogs:
                    decs = self.popup_guard.sweep(dialogs, allow_expected_confirm=True)
                    for dlg, dec in zip(dialogs, decs):
                        if dec.category == PopupCategory.EXPECTED_CONFIRM:
                            dialog_hwnd = dlg.hwnd
                            break
                        if dec.category == PopupCategory.CRITICAL_ALERT:
                            btn = next((b for b in ("确定", "关闭") if b in dlg.buttons), None)
                            if btn:
                                dismiss_dialog(dlg, btn)
                            snap_alert = read_account_snapshot(pid, account_hwnd=acct_hwnd)
                            row_alert = next(
                                (r for r in (snap_alert.orders or []) if (r.get("合同号") or "").strip() == target_no),
                                None,
                            )
                            st_alert = str((row_alert or {}).get("状态") or "").strip()
                            fq_alert = self._parse_row_filled_qty(row_alert)
                            p_alert = parse_wh6_order_status(st_alert)
                            if p_alert == OrderStatus.CANCELED:
                                return ExecutionResult(
                                    True,
                                    False,
                                    "CANCELED",
                                    list(dlg.body_texts),
                                    reconciled_status=st_alert,
                                    filled_quantity=fq_alert,
                                    send_possible=True,
                                )
                            if p_alert == OrderStatus.FILLED:
                                return ExecutionResult(
                                    False,
                                    False,
                                    f"FILLED:{st_alert}",
                                    list(dlg.body_texts),
                                    reconciled_status=st_alert,
                                    filled_quantity=fq_alert,
                                    send_possible=True,
                                )
                            return ExecutionResult(
                                False,
                                False,
                                f"CANCEL_REJECTED:{dec.reason}",
                                list(dlg.body_texts),
                                reconciled_status=st_alert or None,
                                filled_quantity=fq_alert,
                                send_possible=True,
                            )
                        if dec.category == PopupCategory.UNKNOWN:
                            return ExecutionResult(
                                False,
                                False,
                                f"UNKNOWN_POPUP:{dec.reason}",
                                list(dlg.body_texts),
                                reconciled_status=None,
                                definitely_not_sent=False,
                                send_possible=True,
                            )
                    if dialog_hwnd is not None:
                        break
                time.sleep(0.05)
            if dialog_hwnd is None:
                # Check whether WH6 canceled/filled without popping a confirmation dialog
                snap_after = read_account_snapshot(pid, account_hwnd=acct_hwnd)
                if snap_after.orders is None:
                    return ExecutionResult(
                        False,
                        False,
                        "UNKNOWN_ORDERS_UNREADABLE",
                        [],
                        reconciled_status=None,
                        definitely_not_sent=False,
                        send_possible=True,
                    )
                row_after = next(
                    (r for r in snap_after.orders if (r.get("合同号") or "").strip() == target_no),
                    None,
                )
                status_after = str((row_after or {}).get("状态") or "").strip()
                filled_qty = self._parse_row_filled_qty(row_after)
                parsed_status = parse_wh6_order_status(status_after)
                if parsed_status == OrderStatus.CANCELED:
                    return ExecutionResult(
                        True,
                        False,
                        "CANCELED",
                        [],
                        reconciled_status=status_after,
                        filled_quantity=filled_qty,
                        send_possible=True,
                    )
                if parsed_status == OrderStatus.FILLED:
                    return ExecutionResult(
                        False,
                        False,
                        f"FILLED:{status_after}",
                        [],
                        reconciled_status=status_after,
                        filled_quantity=filled_qty,
                        send_possible=True,
                    )
                if parsed_status == OrderStatus.REJECTED:
                    return ExecutionResult(
                        False,
                        False,
                        f"CANCEL_REJECTED:{status_after}",
                        [],
                        reconciled_status=status_after,
                        filled_quantity=filled_qty,
                        send_possible=True,
                    )
                return ExecutionResult(
                    False,
                    False,
                    "UNKNOWN",
                    [],
                    reconciled_status=status_after or None,
                    filled_quantity=filled_qty,
                    definitely_not_sent=False,
                    send_possible=True,
                )

            texts, buttons, cancel_ok, cancel_detail = self._read_and_verify_cancel_confirm_dialog(
                dialog_hwnd,
                target_no,
            )
            cancel_hwnd = buttons.get("取消")
            confirm_hwnd = buttons.get("确定")
            if not cancel_ok or confirm_hwnd is None:
                if cancel_hwnd:
                    _click_hwnd(cancel_hwnd)
                else:
                    _send_escape_if_focused(pid)
                # FIX-R02: Verify dialog actually closed AND re-read target order status/filled_qty
                close_deadline = time.monotonic() + 0.8
                dialog_closed = False
                while time.monotonic() < close_deadline:
                    if not win32gui.IsWindow(dialog_hwnd) or not win32gui.IsWindowVisible(dialog_hwnd):
                        dialog_closed = True
                        break
                    time.sleep(0.05)
                reason = f"CANCEL_DIALOG_MISMATCH:{cancel_detail}" if not cancel_ok else "NO_CONFIRM_BTN"
                dialog_snap_after: AccountSnapshot | None = None
                try:
                    dialog_snap_after = read_account_snapshot(pid, account_hwnd=acct_hwnd)
                except Exception:
                    dialog_snap_after = None
                row_after = (
                    next(
                        (r for r in (dialog_snap_after.orders or []) if (r.get("合同号") or "").strip() == target_no),
                        None,
                    )
                    if dialog_snap_after is not None and dialog_snap_after.orders is not None
                    else None
                )
                status_after = str((row_after or {}).get("状态") or "").strip()
                filled_qty = self._parse_row_filled_qty(row_after)
                parsed_after = parse_wh6_order_status(status_after)
                if parsed_after == OrderStatus.CANCELED:
                    return ExecutionResult(
                        True,
                        False,
                        "CANCELED",
                        texts,
                        reconciled_status=status_after,
                        filled_quantity=filled_qty,
                        definitely_not_sent=False,
                        send_possible=True,
                    )
                if parsed_after == OrderStatus.FILLED:
                    return ExecutionResult(
                        False,
                        False,
                        f"FILLED:{status_after}",
                        texts,
                        reconciled_status=status_after,
                        filled_quantity=filled_qty,
                        definitely_not_sent=False,
                        send_possible=True,
                    )
                if parsed_after == OrderStatus.REJECTED:
                    return ExecutionResult(
                        False,
                        False,
                        f"CANCEL_REJECTED:{status_after}",
                        texts,
                        reconciled_status=status_after,
                        filled_quantity=filled_qty,
                        definitely_not_sent=False,
                        send_possible=True,
                    )
                if (
                    dialog_closed
                    and dialog_snap_after is not None
                    and dialog_snap_after.orders is not None
                    and row_after is not None
                    and parsed_after in {OrderStatus.SUBMITTED, OrderStatus.PARTIAL}
                ):
                    return ExecutionResult(
                        False,
                        False,
                        reason,
                        texts,
                        reconciled_status=status_after,
                        filled_quantity=filled_qty,
                        definitely_not_sent=True,
                        send_possible=True,
                    )
                return ExecutionResult(
                    False,
                    False,
                    f"UNKNOWN_CANCEL_UNVERIFIED:{reason}",
                    texts,
                    reconciled_status=status_after or None,
                    filled_quantity=filled_qty,
                    definitely_not_sent=False,
                    send_possible=True,
                )
            # Click confirm button AT MOST ONCE (no repeated confirm clicks!)
            _click_hwnd(confirm_hwnd)
            return self._reconcile_cancel_status(
                pid,
                acct_hwnd,
                target_no,
                texts=texts,
                dry_run=False,
            )
        except WH6SafetyError as exc:
            raise WH6SafetyError(str(exc), send_possible=True) from exc
        except Exception as exc:
            raise WH6SafetyError(f"撤单越界后执行异常: {exc}", send_possible=True) from exc
