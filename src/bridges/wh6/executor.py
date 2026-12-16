"""Safety-guarded WH6 desktop order/close/cancel executor."""

from __future__ import annotations

from dataclasses import dataclass
import ctypes
import threading
import time
from typing import Any

import comtypes.client
import win32api
import win32con
import win32gui
import win32process

try:
    ctypes.WinDLL('user32', use_last_error=True).SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
except (AttributeError, OSError):
    pass

from bridges.wh6.guard import WH6SafetyError, read_window_text, verify_simulation_process
from bridges.wh6.reader import AccountSnapshot, read_account_snapshot
from bridges.wh6.window import ensure_account_window, restore_and_focus

_WM_INPUTLANGCHANGEREQUEST = 0x0050
_EN_US_HKL = 0x04090409
_INPUT_KEYBOARD = 1
_KEYEVENTF_KEYUP = 0x0002
_KEYEVENTF_UNICODE = 0x0004


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ('dx', ctypes.c_long),
        ('dy', ctypes.c_long),
        ('mouseData', ctypes.c_ulong),
        ('dwFlags', ctypes.c_ulong),
        ('time', ctypes.c_ulong),
        ('dwExtraInfo', ctypes.POINTER(ctypes.c_ulong)),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ('wVk', ctypes.c_ushort),
        ('wScan', ctypes.c_ushort),
        ('dwFlags', ctypes.c_ulong),
        ('time', ctypes.c_ulong),
        ('dwExtraInfo', ctypes.POINTER(ctypes.c_ulong)),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [('mi', _MOUSEINPUT), ('ki', _KEYBDINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [
        ('type', ctypes.c_ulong),
        ('union', _INPUT_UNION),
    ]


def _send_unicode_char(hwnd: int, ch: str) -> None:
    code = ord(ch)
    down = _INPUT(type=_INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(0, code, _KEYEVENTF_UNICODE, 0, None)))
    up = _INPUT(type=_INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(0, code, _KEYEVENTF_UNICODE | _KEYEVENTF_KEYUP, 0, None)))
    arr = (_INPUT * 2)(down, up)
    ctypes.WinDLL('user32').SendInput(2, arr, ctypes.sizeof(_INPUT))

_ACTION_EXPECTATIONS = {
    'BUY_OPEN': ('买', '开'),
    'SELL_OPEN': ('卖', '开'),
    'SELL_CLOSE': ('卖', '平'),
    'BUY_CLOSE': ('买', '平'),
}


_PRICE_MODE_LABELS = {
    'QUEUE': '排队价',
    'OPPONENT': '对手价',
    'LIMIT_BOARD': '停板价',
    'LAST': '最新价',
    'OVER': '超价',
}


@dataclass(frozen=True)
class OrderIntent:
    contract: str
    action: str  # BUY_OPEN | SELL_OPEN | SELL_CLOSE | BUY_CLOSE
    lots: int
    price_mode: str = 'LIMIT'  # LIMIT | OPPONENT | QUEUE | LAST | OVER | LIMIT_BOARD
    price: str | None = None
    dry_run: bool = True


@dataclass(frozen=True)
class ExecutionResult:
    ok: bool
    dry_run: bool
    reason: str
    dialog_texts: list[str]
    contract_readback: str | None = None
    reconciled_status: str | None = None


def _get_uia():
    uia = comtypes.client.GetModule('UIAutomationCore.dll')
    client = comtypes.client.CreateObject(uia.CUIAutomation, interface=uia.IUIAutomation)
    return uia, client


def _find_child_by_aid(account_hwnd: int, aid: int) -> int | None:
    found: list[int] = []

    def _cb(hwnd: int, _: Any) -> bool:
        try:
            if win32gui.GetDlgCtrlID(hwnd) == aid:
                found.append(hwnd)
                return False
        except win32gui.error:
            pass
        return True

    win32gui.EnumChildWindows(account_hwnd, _cb, None)
    return found[0] if found else None


def ensure_english_ime(hwnd: int) -> None:
    """Request US-English keyboard layout on target window to prevent Chinese IME interception (B01)."""
    win32api.PostMessage(hwnd, _WM_INPUTLANGCHANGEREQUEST, 0, _EN_US_HKL)


def _read_control_text(hwnd: int) -> str:
    length = win32gui.SendMessage(hwnd, win32con.WM_GETTEXTLENGTH, 0, 0)
    if length <= 0:
        return ''
    import ctypes
    buf = ctypes.create_unicode_buffer(length + 2)
    win32gui.SendMessage(hwnd, win32con.WM_GETTEXT, len(buf), buf)
    return buf.value.strip()


def _focus_child_by_click(hwnd: int) -> None:
    left, top, right, bottom = win32gui.GetWindowRect(hwnd)
    cx = (left + right) // 2
    cy = (top + bottom) // 2
    win32api.SetCursorPos((cx, cy))
    win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, cx, cy, 0, 0)
    win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, cx, cy, 0, 0)
    time.sleep(0.05)


def _send_text(hwnd: int, text: str, *, press_enter: bool = False) -> None:
    _focus_child_by_click(hwnd)
    win32api.keybd_event(win32con.VK_END, 0, win32con.KEYEVENTF_EXTENDEDKEY, 0)
    win32api.keybd_event(win32con.VK_END, 0, win32con.KEYEVENTF_EXTENDEDKEY | win32con.KEYEVENTF_KEYUP, 0)
    time.sleep(0.02)
    for _ in range(24):
        win32api.keybd_event(win32con.VK_BACK, 0, 0, 0)
        win32api.keybd_event(win32con.VK_BACK, 0, win32con.KEYEVENTF_KEYUP, 0)
    time.sleep(0.03)
    for ch in text:
        _send_unicode_char(hwnd, ch)
        time.sleep(0.02)
    if press_enter:
        time.sleep(0.05)
        win32api.keybd_event(win32con.VK_RETURN, 0, 0, 0)
        win32api.keybd_event(win32con.VK_RETURN, 0, win32con.KEYEVENTF_KEYUP, 0)


def _click_hwnd(hwnd: int) -> None:
    win32gui.SendMessage(hwnd, win32con.BM_CLICK, 0, 0)


def _find_modal_dialog(pid: int, exclude_hwnds: set[int], *, allow_empty_title: bool = False) -> int | None:
    found: list[int] = []

    def _cb(hwnd: int, _: Any) -> None:
        if hwnd in exclude_hwnds:
            return
        if win32process.GetWindowThreadProcessId(hwnd)[1] != pid:
            return
        if not win32gui.IsWindowVisible(hwnd):
            return
        if win32gui.GetClassName(hwnd) == '#32770' and (allow_empty_title or read_window_text(hwnd).strip()):
            found.append(hwnd)

    win32gui.EnumWindows(_cb, None)
    return found[0] if found else None


def _visible_price_edit(acct_hwnd: int) -> int | None:
    for aid in (3431, 3524):
        hwnd = _find_child_by_aid(acct_hwnd, aid)
        if hwnd is not None and win32gui.IsWindowVisible(hwnd):
            return hwnd
    return _find_child_by_aid(acct_hwnd, 3524) or _find_child_by_aid(acct_hwnd, 3431)


def _read_dialog_texts(dialog_hwnd: int) -> tuple[list[str], dict[str, int]]:
    texts: list[str] = []
    buttons: dict[str, int] = {}
    title = read_window_text(dialog_hwnd).strip()
    if title:
        texts.append(title)

    def _cb(hwnd: int, _: Any) -> bool:
        cls = win32gui.GetClassName(hwnd)
        txt = read_window_text(hwnd).strip()
        if txt:
            texts.append(txt)
        if cls == 'Button' and txt:
            buttons[txt] = hwnd
        return True

    win32gui.EnumChildWindows(dialog_hwnd, _cb, None)
    return texts, buttons


def _select_list_row(pid: int, account_hwnd: int, table_aid: int, predicate) -> bool:
    uia, client = _get_uia()
    root = client.ElementFromHandle(account_hwnd)
    cond = client.CreatePropertyCondition(uia.UIA_AutomationIdPropertyId, str(table_aid))
    table = root.FindFirst(uia.TreeScope_Descendants, cond)
    if not table:
        return False
    items = table.FindAll(
        uia.TreeScope_Children,
        client.CreatePropertyCondition(uia.UIA_ControlTypePropertyId, uia.UIA_ListItemControlTypeId),
    )
    if not items:
        return False
    headers_el = table.FindAll(
        uia.TreeScope_Descendants,
        client.CreatePropertyCondition(uia.UIA_ControlTypePropertyId, uia.UIA_HeaderItemControlTypeId),
    )
    headers = [(headers_el.GetElement(i).CurrentName or '').strip() for i in range(headers_el.Length)] if headers_el else []
    for i in range(items.Length):
        item = items.GetElement(i)
        children = item.FindAll(
            uia.TreeScope_Children,
            client.CreatePropertyCondition(uia.UIA_ControlTypePropertyId, uia.UIA_TextControlTypeId),
        )
        cells = [(children.GetElement(j).CurrentName or '').strip() for j in range(children.Length)] if children else []
        if not cells or any(c == '合计' for c in cells[:2]):
            continue
        row = dict(zip(headers, cells)) if headers and len(cells) == len(headers) else {}
        if predicate(row):
            rect = item.CurrentBoundingRectangle
            cx = (rect.left + rect.right) // 2
            cy = (rect.top + rect.bottom) // 2
            win32api.SetCursorPos((cx, cy))
            win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, cx, cy, 0, 0)
            win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, cx, cy, 0, 0)
            time.sleep(0.1)
            return True
    return False


class WH6Executor:
    """Guarded WH6 desktop executor. Always validates simulation lock & confirmation dialogs."""

    _lock = threading.Lock()

    def __init__(self, pid: int | None = None) -> None:
        self.pid = pid

    def _prepare(self) -> tuple[int, int, AccountSnapshot]:
        info = verify_simulation_process(self.pid)
        acct_hwnd = ensure_account_window(info.pid, open_if_missing=True)
        restore_and_focus(acct_hwnd)
        ensure_english_ime(acct_hwnd)
        snap = read_account_snapshot(info.pid, account_hwnd=acct_hwnd)
        return info.pid, acct_hwnd, snap

    def set_contract(self, pid: int, acct_hwnd: int, contract: str) -> str:
        pre = read_account_snapshot(pid, account_hwnd=acct_hwnd)
        if (pre.current_contract or '').upper() == contract.upper():
            return pre.current_contract or contract
        edit_hwnd = _find_child_by_aid(acct_hwnd, 1001)
        if edit_hwnd is None:
            raise WH6SafetyError('未找到合约输入框 (1001)')
        ensure_english_ime(edit_hwnd)
        _send_text(edit_hwnd, contract, press_enter=True)
        deadline = time.monotonic() + 2.5
        readback = None
        while time.monotonic() < deadline:
            time.sleep(0.2)
            txt = _read_control_text(edit_hwnd)
            if txt.upper() == contract.upper():
                snap = read_account_snapshot(pid, account_hwnd=acct_hwnd)
                readback = snap.current_contract or txt
                if readback.upper() == contract.upper():
                    return readback
            else:
                readback = txt
        raise WH6SafetyError(f'合约切换校验失败: 期望 {contract}, 实际 {readback}')

    def set_lots(self, acct_hwnd: int, lots: int) -> None:
        if lots <= 0:
            raise WH6SafetyError(f'手数必须为正整数: {lots}')
        edit_hwnd = _find_child_by_aid(acct_hwnd, 1976)
        if edit_hwnd is None:
            raise WH6SafetyError('未找到手数输入框 (1976)')
        if _read_control_text(edit_hwnd) == str(lots):
            return
        _send_text(edit_hwnd, str(lots), press_enter=False)
        time.sleep(0.08)
        readback = _read_control_text(edit_hwnd)
        if readback != str(lots):
            raise WH6SafetyError(f'手数回读校验失败: 期望 {lots}, 实际 {readback!r}')

    def set_price_mode(self, pid: int, acct_hwnd: int, price_mode: str) -> None:
        label = _PRICE_MODE_LABELS.get(price_mode)
        if label is None:
            raise WH6SafetyError(f'不支持的出价模式: {price_mode}')
        mode_edit = _find_child_by_aid(acct_hwnd, 3524)
        if mode_edit is not None and win32gui.IsWindowVisible(mode_edit) and _read_control_text(mode_edit) == label:
            return
        btn = _find_child_by_aid(acct_hwnd, 2721)
        if btn is None:
            raise WH6SafetyError('未找到出价方式按钮 (2721)')
        _focus_child_by_click(btn)
        deadline = time.monotonic() + 1.5
        panel_hwnd = None
        while time.monotonic() < deadline:
            panel_hwnd = _find_modal_dialog(pid, {acct_hwnd}, allow_empty_title=True)
            if panel_hwnd is not None:
                break
            time.sleep(0.05)
        if panel_hwnd is None:
            raise WH6SafetyError('未弹出出价方式选择面板')
        _, buttons = _read_dialog_texts(panel_hwnd)
        target_btn = buttons.get(label)
        if target_btn is None:
            win32api.keybd_event(win32con.VK_ESCAPE, 0, 0, 0)
            win32api.keybd_event(win32con.VK_ESCAPE, 0, win32con.KEYEVENTF_KEYUP, 0)
            raise WH6SafetyError(f'出价面板中未找到 {label!r}')
        _focus_child_by_click(target_btn)
        time.sleep(0.1)

    def set_limit_price(self, acct_hwnd: int, price: str) -> None:
        edit_hwnd = _visible_price_edit(acct_hwnd)
        if edit_hwnd is None:
            raise WH6SafetyError('未找到出价输入框 (3431/3524)')
        current = _read_control_text(edit_hwnd)
        if current in _PRICE_MODE_LABELS.values():
            left, top, right, _ = win32gui.GetWindowRect(edit_hwnd)
            sx, sy = right + 10, top + 6
            win32api.SetCursorPos((sx, sy))
            win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, sx, sy, 0, 0)
            win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, sx, sy, 0, 0)
            time.sleep(0.12)
            edit_hwnd = _visible_price_edit(acct_hwnd) or edit_hwnd
        readback = ''
        for attempt in range(2):
            _send_text(edit_hwnd, price, press_enter=False)
            time.sleep(0.15)
            readback = _read_control_text(edit_hwnd)
            if readback == price:
                return
            time.sleep(0.1)
            readback = _read_control_text(edit_hwnd)
            if readback == price:
                return
        raise WH6SafetyError(f'价格回读校验失败: 期望 {price}, 实际 {readback!r}')

    def reconcile_after_submit(
        self,
        pid: int,
        acct_hwnd: int,
        contract: str,
        before_orders: list[dict[str, str]],
        *,
        timeout: float = 3.0,
    ) -> str:
        before_ids = {(r.get('合同号') or '').strip() for r in before_orders}
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            dlg = _find_modal_dialog(pid, {acct_hwnd})
            if dlg is not None:
                texts, _ = _read_dialog_texts(dlg)
                joined = ' '.join(texts)
                if '闭市' in joined or '失败' in joined or '拒绝' in joined or '不足' in joined:
                    return f'REJECTED:{joined}'
            snap = read_account_snapshot(pid, account_hwnd=acct_hwnd)
            if snap.orders:
                new_rows = [
                    r for r in snap.orders
                    if (r.get('合约') or '').upper() == contract.upper()
                    and (r.get('合同号') or '').strip() not in before_ids
                ]
                if new_rows:
                    return f"ORDER:{new_rows[-1].get('状态', 'UNKNOWN')}:{new_rows[-1].get('合同号', '')}"
            time.sleep(0.25)
        return 'UNKNOWN_TIMEOUT'

    def submit_order(self, intent: OrderIntent) -> ExecutionResult:
        with self._lock:
            return self._submit_order_locked(intent)

    def _submit_order_locked(self, intent: OrderIntent) -> ExecutionResult:
        if intent.action not in _ACTION_EXPECTATIONS:
            raise WH6SafetyError(f'不支持的交易动作: {intent.action}')
        pid, acct_hwnd, snap = self._prepare()
        if snap.positions is None:
            raise WH6SafetyError('当前未处于持仓页，无法确认持仓与按钮映射')

        contract_rb = self.set_contract(pid, acct_hwnd, intent.contract)
        self.set_lots(acct_hwnd, intent.lots)
        if intent.price_mode == 'LIMIT':
            if not intent.price:
                raise WH6SafetyError('LIMIT 模式必须提供 price')
            self.set_limit_price(acct_hwnd, intent.price)
        else:
            self.set_price_mode(pid, acct_hwnd, intent.price_mode)

        if intent.action in {'SELL_CLOSE', 'BUY_CLOSE'}:
            target_dir = '多' if intent.action == 'SELL_CLOSE' else '空'
            has_pos = any(
                (r.get('合约') or '').upper() == intent.contract.upper() and r.get('方向') == target_dir
                for r in snap.positions
            )
            if not has_pos:
                raise WH6SafetyError(f'未找到 {intent.contract} {target_dir} 仓，拒绝平仓')
            if not _select_list_row(
                pid, acct_hwnd, 2410,
                lambda r: (r.get('合约') or '').upper() == intent.contract.upper() and r.get('方向') == target_dir,
            ):
                raise WH6SafetyError(f'无法在持仓表中选中 {intent.contract} {target_dir} 行')
            button_aid = 3520
        elif intent.action == 'BUY_OPEN':
            button_aid = 2026
        else:
            button_aid = 2027

        btn_hwnd = _find_child_by_aid(acct_hwnd, button_aid)
        if btn_hwnd is None:
            raise WH6SafetyError(f'未找到交易按钮 ({button_aid})')
        _focus_child_by_click(btn_hwnd)

        deadline = time.monotonic() + 2.0
        dialog_hwnd = None
        while time.monotonic() < deadline:
            dialog_hwnd = _find_modal_dialog(pid, {acct_hwnd})
            if dialog_hwnd is not None:
                break
            time.sleep(0.05)
        if dialog_hwnd is None:
            return ExecutionResult(False, intent.dry_run, '未弹出操作确认框，已中止', [], contract_rb)

        time.sleep(0.15)
        texts, buttons = _read_dialog_texts(dialog_hwnd)
        joined = ' '.join(texts)
        exp_dir, exp_offset = _ACTION_EXPECTATIONS[intent.action]
        verified = (
            intent.contract.upper() in joined.upper()
            and exp_dir in joined
            and exp_offset in joined
            and str(intent.lots) in joined
        )

        cancel_hwnd = buttons.get('取消')
        confirm_hwnd = buttons.get('确定')
        if intent.dry_run or not verified or confirm_hwnd is None:
            if cancel_hwnd:
                _click_hwnd(cancel_hwnd)
            else:
                win32api.keybd_event(win32con.VK_ESCAPE, 0, 0, 0)
                win32api.keybd_event(win32con.VK_ESCAPE, 0, win32con.KEYEVENTF_KEYUP, 0)
            reason = 'DRY_RUN_CANCELLED' if intent.dry_run else ('DIALOG_MISMATCH' if not verified else 'NO_CONFIRM_BTN')
            return ExecutionResult(intent.dry_run and verified, intent.dry_run, reason, texts, contract_rb)

        _click_hwnd(confirm_hwnd)
        reconciled = self.reconcile_after_submit(pid, acct_hwnd, intent.contract, snap.orders or [])
        return ExecutionResult(True, False, 'CONFIRMED', texts, contract_rb, reconciled)

    def cancel_order(self, contract_no: str, *, dry_run: bool = True) -> ExecutionResult:
        with self._lock:
            return self._cancel_order_locked(contract_no, dry_run=dry_run)

    def _cancel_order_locked(self, contract_no: str, *, dry_run: bool = True) -> ExecutionResult:
        pid, acct_hwnd, _ = self._prepare()
        if not _select_list_row(pid, acct_hwnd, 2411, lambda r: (r.get('合同号') or '').strip() == contract_no.strip()):
            return ExecutionResult(False, dry_run, f'未在委托表中找到合同号 {contract_no}', [])

        btn_hwnd = _find_child_by_aid(acct_hwnd, 1994)
        if btn_hwnd is None:
            raise WH6SafetyError('未找到撤单按钮 (1994)')
        _click_hwnd(btn_hwnd)

        deadline = time.monotonic() + 2.0
        dialog_hwnd = None
        while time.monotonic() < deadline:
            dialog_hwnd = _find_modal_dialog(pid, {acct_hwnd})
            if dialog_hwnd is not None:
                break
            time.sleep(0.05)
        if dialog_hwnd is None:
            return ExecutionResult(False, dry_run, '未弹出撤单确认框', [])

        time.sleep(0.15)
        texts, buttons = _read_dialog_texts(dialog_hwnd)
        cancel_hwnd = buttons.get('取消')
        confirm_hwnd = buttons.get('确定')
        if dry_run or confirm_hwnd is None:
            if cancel_hwnd:
                _click_hwnd(cancel_hwnd)
            return ExecutionResult(dry_run, dry_run, 'DRY_RUN_CANCELLED', texts)
        _click_hwnd(confirm_hwnd)
        time.sleep(0.15)
        if win32gui.IsWindow(dialog_hwnd) and win32gui.IsWindowVisible(dialog_hwnd):
            _focus_child_by_click(confirm_hwnd)
            time.sleep(0.15)
        return ExecutionResult(True, False, 'CANCEL_CONFIRMED', texts)
