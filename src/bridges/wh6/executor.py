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
from bridges.wh6.status import parse_row_filled_qty, parse_wh6_order_status
from contracts import OrderStatus
from bridges.wh6.ui_tree import (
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
from contracts import BridgeError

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
    dry_run: bool = False


@dataclass(frozen=True)
class ExecutionResult:
    ok: bool
    dry_run: bool
    reason: str
    dialog_texts: list[str]
    contract_readback: str | None = None
    reconciled_status: str | None = None
    filled_quantity: int | None = None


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


def _send_message_timeout(hwnd: int, msg: int, wparam: int = 0, lparam: Any = 0, *, timeout_ms: int = 2000) -> int:
    """Send a Win32 message with SMTO_ABORTIFHUNG so a hung UI thread cannot deadlock the caller."""
    try:
        _, result = win32gui.SendMessageTimeout(
            hwnd,
            msg,
            wparam,
            lparam,
            win32con.SMTO_ABORTIFHUNG,
            timeout_ms,
        )
        return int(result)
    except Exception as exc:
        raise WH6SafetyError(f'WH6 窗口消息超时或失败 (hwnd={hwnd}, msg={msg}): {exc}') from exc


def _read_control_text(hwnd: int) -> str:
    length = _send_message_timeout(hwnd, win32con.WM_GETTEXTLENGTH, 0, 0)
    if length <= 0:
        return ''
    import ctypes
    buf = ctypes.create_unicode_buffer(length + 2)
    _send_message_timeout(hwnd, win32con.WM_GETTEXT, len(buf), buf)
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


def _set_via_uia_value(hwnd: int, text: str, *, press_enter: bool = False) -> bool:
    """Set control value via UIA ValuePattern.SetValue (verified on WH6 1001/1974/1976)."""
    try:
        uia, client = _get_uia()
        el = client.ElementFromHandle(hwnd)
        pat = el.GetCurrentPattern(uia.UIA_ValuePatternId)
        if not pat:
            return False
        val_pat = pat.QueryInterface(uia.IUIAutomationValuePattern)
        _focus_child_by_click(hwnd)
        val_pat.SetValue(text)
        if press_enter:
            time.sleep(0.04)
            win32api.keybd_event(win32con.VK_RETURN, 0, 0, 0)
            win32api.keybd_event(win32con.VK_RETURN, 0, win32con.KEYEVENTF_KEYUP, 0)
        return True
    except Exception:
        return False


def _snapshot_clipboard(win32clipboard) -> list[tuple[int, Any]] | None:
    """Capture all copyable clipboard formats; return None if an un-copyable handle format would be lost."""
    # GDI / metafile / owner-display handles cannot be safely round-tripped via Get/SetClipboardData.
    unsafe_handle_formats = {
        win32con.CF_BITMAP,
        win32con.CF_METAFILEPICT,
        win32con.CF_ENHMETAFILE,
        win32con.CF_PALETTE,
        win32con.CF_OWNERDISPLAY,
        win32con.CF_DSPBTM if hasattr(win32con, "CF_DSPBTM") else -1,
    }
    saved: list[tuple[int, Any]] = []
    fmt = 0
    while True:
        fmt = win32clipboard.EnumClipboardFormats(fmt)
        if fmt == 0:
            break
        if fmt in unsafe_handle_formats:
            # Allow CF_BITMAP only if a DIB/DIBV5 representation is also available.
            if fmt == win32con.CF_BITMAP and (
                win32clipboard.IsClipboardFormatAvailable(win32con.CF_DIB)
                or win32clipboard.IsClipboardFormatAvailable(getattr(win32con, "CF_DIBV5", 17))
            ):
                continue
            return None
        try:
            data = win32clipboard.GetClipboardData(fmt)
        except Exception:
            return None
        if isinstance(data, (str, bytes, bytearray, tuple, list)):
            saved.append((fmt, data))
        else:
            return None
    return saved


def _set_via_clipboard(hwnd: int, text: str, *, press_enter: bool = False) -> bool:
    """Clear via Win32 EM_SETSEL+WM_CLEAR (Ctrl+A is ignored by WH6 1001) and paste with full backup."""
    import win32clipboard

    backup: list[tuple[int, Any]] | None = None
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
    except Exception:
        return False

    try:
        _focus_child_by_click(hwnd)
        _send_message_timeout(hwnd, win32con.EM_SETSEL, 0, -1)
        _send_message_timeout(hwnd, win32con.WM_CLEAR, 0, 0)
        time.sleep(0.02)
        win32api.keybd_event(win32con.VK_CONTROL, 0, 0, 0)
        win32api.keybd_event(ord("V"), 0, 0, 0)
        time.sleep(0.02)
        win32api.keybd_event(ord("V"), 0, win32con.KEYEVENTF_KEYUP, 0)
        win32api.keybd_event(win32con.VK_CONTROL, 0, win32con.KEYEVENTF_KEYUP, 0)
        if press_enter:
            time.sleep(0.04)
            win32api.keybd_event(win32con.VK_RETURN, 0, 0, 0)
            win32api.keybd_event(win32con.VK_RETURN, 0, win32con.KEYEVENTF_KEYUP, 0)
        return True
    except Exception:
        return False
    finally:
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
) -> str:
    """Set control text using live-verified priority: UIA ValuePattern -> Clipboard -> SendInput."""
    def _matches(val: str) -> bool:
        return val.upper() == text.upper() if case_insensitive else val == text

    if _set_via_uia_value(hwnd, text, press_enter=press_enter):
        time.sleep(0.06)
        if _matches(_read_control_text(hwnd)):
            return "UIA_VALUE"

    if _set_via_clipboard(hwnd, text, press_enter=press_enter):
        time.sleep(0.06)
        if _matches(_read_control_text(hwnd)):
            return "CLIPBOARD"

    _send_text(hwnd, text, press_enter=press_enter)
    return "SEND_TEXT"


def _click_hwnd(hwnd: int) -> None:
    """Post BM_CLICK asynchronously so buttons that spawn modal dialogs cannot deadlock."""
    win32gui.PostMessage(hwnd, win32con.BM_CLICK, 0, 0)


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


def _visible_price_edit(acct_hwnd: int, primary_aid: int = 3524, alt_aid: int = 3431) -> int | None:
    for aid in (alt_aid, primary_aid):
        hwnd = _find_child_by_aid(acct_hwnd, aid)
        if hwnd is not None and win32gui.IsWindowVisible(hwnd):
            return hwnd
    return _find_child_by_aid(acct_hwnd, primary_aid) or _find_child_by_aid(acct_hwnd, alt_aid)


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


WH6_UI_LOCK = threading.RLock()


class WH6Executor:
    """Guarded WH6 desktop executor. Always validates simulation lock & confirmation dialogs."""

    _lock = WH6_UI_LOCK

    def __init__(
        self,
        pid: int | None = None,
        *,
        ui_map: WH6UIMap | None = None,
        popup_guard: PopupGuard | None = None,
        ui_router: UIRouter | None = None,
    ) -> None:
        self.pid = pid
        self.ui_map = ui_map or load_ui_map()
        self.popup_guard = popup_guard or PopupGuard(self.ui_map, dismiss_fn=dismiss_dialog)
        self.classifier = ScreenClassifier(self.ui_map)
        self.ui_router = ui_router or UIRouter(
            self.ui_map,
            classifier=self.classifier,
            popup_guard=self.popup_guard,
        )

    def _aid(self, control_name: str, default: int, *, use_fallback: bool = False) -> int:
        spec = self.ui_map.get_control("ACCOUNT_WINDOW", control_name)
        if spec is None:
            return default
        raw = (spec.fallback_id if use_fallback and spec.fallback_id else spec.automation_id)
        try:
            return int(raw) if raw else default
        except ValueError:
            return default

    def _sweep_popups(
        self,
        pid: int,
        *,
        allow_expected_confirm: bool = False,
        exclude_hwnds: set[int] | None = None,
    ) -> list[PopupDecision]:
        dialogs = collect_dialogs(pid, self.ui_map, exclude_hwnds=exclude_hwnds)
        if not dialogs:
            return []
        return self.popup_guard.sweep(dialogs, allow_expected_confirm=allow_expected_confirm)

    def _prepare(self) -> tuple[int, int, AccountSnapshot]:
        info = verify_simulation_process(self.pid)
        decisions = self._sweep_popups(info.pid, allow_expected_confirm=False)
        blocking = self.popup_guard.has_blocking_alert(decisions)
        if blocking is not None:
            raise WH6SafetyError(blocking.reason)

        acct_hwnd = ensure_account_window(info.pid, open_if_missing=True)
        restore_and_focus(acct_hwnd)
        ensure_english_ime(acct_hwnd)
        snap = read_account_snapshot(info.pid, account_hwnd=acct_hwnd)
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
            snap = read_account_snapshot(info.pid, account_hwnd=acct_hwnd)
        return info.pid, acct_hwnd, snap

    def set_contract(self, pid: int, acct_hwnd: int, contract: str) -> str:
        pre = read_account_snapshot(pid, account_hwnd=acct_hwnd)
        if (pre.current_contract or '').upper() == contract.upper():
            return pre.current_contract or contract
        edit_aid = self._aid("contract_edit", 1001, use_fallback=True)
        edit_hwnd = _find_child_by_aid(acct_hwnd, edit_aid)
        if edit_hwnd is None:
            raise WH6SafetyError(f'未找到合约输入框 ({edit_aid})')
        ensure_english_ime(edit_hwnd)
        _set_text_fast(edit_hwnd, contract, press_enter=True, case_insensitive=True)
        deadline = time.monotonic() + 2.5
        input_readback: str | None = None
        panel_readback: str | None = None
        while time.monotonic() < deadline:
            time.sleep(0.2)
            txt = _read_control_text(edit_hwnd)
            input_readback = txt
            if txt.upper() == contract.upper():
                snap = read_account_snapshot(pid, account_hwnd=acct_hwnd)
                panel_readback = snap.current_contract
                # Strict verification: edit box text alone does NOT prove the trading panel switched.
                if panel_readback and panel_readback.upper() == contract.upper():
                    return panel_readback
        raise WH6SafetyError(
            f'合约切换校验失败: 期望 {contract}, 输入框={input_readback!r}, 面板={panel_readback!r}'
        )

    def set_lots(self, acct_hwnd: int, lots: int) -> None:
        if lots <= 0:
            raise WH6SafetyError(f'手数必须为正整数: {lots}')
        lots_aid = self._aid("lots_edit", 1976)
        edit_hwnd = _find_child_by_aid(acct_hwnd, lots_aid)
        if edit_hwnd is None:
            raise WH6SafetyError(f'未找到手数输入框 ({lots_aid})')
        if _read_control_text(edit_hwnd) == str(lots):
            return
        _set_text_fast(edit_hwnd, str(lots), press_enter=False)
        time.sleep(0.08)
        readback = _read_control_text(edit_hwnd)
        if readback != str(lots):
            raise WH6SafetyError(f'手数回读校验失败: 期望 {lots}, 实际 {readback!r}')

    def set_price_mode(self, pid: int, acct_hwnd: int, price_mode: str) -> None:
        label = _PRICE_MODE_LABELS.get(price_mode)
        if label is None:
            raise WH6SafetyError(f'不支持的出价模式: {price_mode}')
        price_aid = self._aid("price_edit", 3524)
        mode_edit = _find_child_by_aid(acct_hwnd, price_aid)
        if mode_edit is not None and win32gui.IsWindowVisible(mode_edit) and _read_control_text(mode_edit) == label:
            return
        btn_aid = self._aid("price_mode_btn", 2721)
        btn = _find_child_by_aid(acct_hwnd, btn_aid)
        if btn is None:
            raise WH6SafetyError(f'未找到出价方式按钮 ({btn_aid})')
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
        primary_aid = self._aid("price_edit", 3524)
        alt_aid = self._aid("price_edit_alt", 3431)
        edit_hwnd = _visible_price_edit(acct_hwnd, primary_aid, alt_aid)
        if edit_hwnd is None:
            raise WH6SafetyError(f'未找到出价输入框 ({alt_aid}/{primary_aid})')
        current = _read_control_text(edit_hwnd)
        if current in _PRICE_MODE_LABELS.values():
            left, top, right, _ = win32gui.GetWindowRect(edit_hwnd)
            sx, sy = right + 10, top + 6
            win32api.SetCursorPos((sx, sy))
            win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, sx, sy, 0, 0)
            win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, sx, sy, 0, 0)
            time.sleep(0.12)
            edit_hwnd = _visible_price_edit(acct_hwnd, primary_aid, alt_aid) or edit_hwnd
        if _read_control_text(edit_hwnd) == price:
            return
        readback = ''
        for _ in range(2):
            _set_text_fast(edit_hwnd, price, press_enter=False)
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
        before_ids = {
            cno
            for r in before_orders
            if (cno := (r.get('合同号') or '').strip())
        }
        before_count = len(before_orders)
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
                    return f'REJECTED:{dec.reason}'
            snap = read_account_snapshot(pid, account_hwnd=acct_hwnd)
            if snap.orders:
                # 1) Prefer rows that already received a new non-empty exchange 合同号
                assigned_rows = [
                    r for r in snap.orders
                    if (r.get('合约') or '').upper() == contract.upper()
                    and (cno := (r.get('合同号') or '').strip())
                    and cno not in before_ids
                ]
                if assigned_rows:
                    row = assigned_rows[-1]
                    return f"ORDER:{row.get('状态', 'UNKNOWN')}:{(row.get('合同号') or '').strip()}"
                # 2) Check newly added rows without 合同号 (e.g. transient '已发' or immediate '废单')
                if len(snap.orders) > before_count:
                    contract_rows = [
                        r for r in snap.orders
                        if (r.get('合约') or '').upper() == contract.upper()
                        and not (r.get('合同号') or '').strip()
                    ]
                    if contract_rows:
                        row = contract_rows[-1]
                        st_txt = str(row.get('状态') or '').strip()
                        if parse_wh6_order_status(st_txt) == OrderStatus.REJECTED:
                            return f"REJECTED:{st_txt}:{row.get('状态说明', '')}".rstrip(':')
                        if st_txt:
                            last_transient_status = st_txt
            time.sleep(0.25)
        if last_transient_status:
            return f"ORDER:{last_transient_status}:"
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
            pos_table_aid = self._aid("positions_table", 2410)
            if not _select_list_row(
                pid, acct_hwnd, pos_table_aid,
                lambda r: (r.get('合约') or '').upper() == intent.contract.upper() and r.get('方向') == target_dir,
            ):
                raise WH6SafetyError(f'无法在持仓表中选中 {intent.contract} {target_dir} 行')
            button_aid = self._aid("close_btn", 3520)
        elif intent.action == 'BUY_OPEN':
            button_aid = self._aid("buy_open_btn", 2026)
        else:
            button_aid = self._aid("sell_open_btn", 2027)

        btn_hwnd = _find_child_by_aid(acct_hwnd, button_aid)
        if btn_hwnd is None:
            raise WH6SafetyError(f'未找到交易按钮 ({button_aid})')
        _focus_child_by_click(btn_hwnd)

        deadline = time.monotonic() + 2.0
        dialog_hwnd = None
        while time.monotonic() < deadline:
            # Sweep safe popups while looking for expected confirm or critical rejection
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
                        return ExecutionResult(False, intent.dry_run, dec.reason, list(dlg.body_texts), contract_rb)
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
        if reconciled.startswith('REJECTED:'):
            return ExecutionResult(False, False, reconciled, texts, contract_rb, reconciled)
        return ExecutionResult(True, False, 'CONFIRMED', texts, contract_rb, reconciled)

    def cancel_order(self, contract_no: str, *, dry_run: bool = False) -> ExecutionResult:
        with self._lock:
            return self._cancel_order_locked(contract_no, dry_run=dry_run)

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
        last_status = ''
        last_filled: int | None = None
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
                            f'CANCEL_REJECTED:{dec.reason}',
                            list(texts) + list(dlg.body_texts),
                            reconciled_status=last_status or None,
                            filled_quantity=last_filled,
                        )

            snap_after = read_account_snapshot(pid, account_hwnd=acct_hwnd)
            row_after = next(
                (r for r in (snap_after.orders or []) if (r.get('合同号') or '').strip() == target_no),
                None,
            )
            status_after = str((row_after or {}).get('状态') or '').strip()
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
                    'CANCELED',
                    texts,
                    reconciled_status=status_after,
                    filled_quantity=last_filled,
                )
            if parsed_status == OrderStatus.FILLED:
                return ExecutionResult(
                    False,
                    dry_run,
                    f'FILLED:{status_after}',
                    texts,
                    reconciled_status=status_after,
                    filled_quantity=last_filled,
                )
            if parsed_status == OrderStatus.REJECTED:
                return ExecutionResult(
                    False,
                    dry_run,
                    f'CANCEL_REJECTED:{status_after}',
                    texts,
                    reconciled_status=status_after,
                    filled_quantity=last_filled,
                )

            if time.monotonic() >= deadline:
                return ExecutionResult(
                    False,
                    dry_run,
                    'CANCEL_REQUESTED',
                    texts,
                    reconciled_status=last_status or None,
                    filled_quantity=last_filled,
                )
            time.sleep(0.15)

    def _cancel_order_locked(self, contract_no: str, *, dry_run: bool = False) -> ExecutionResult:
        pid, acct_hwnd, _ = self._prepare()
        ord_table_aid = self._aid("orders_table", 2411)
        if not _select_list_row(pid, acct_hwnd, ord_table_aid, lambda r: (r.get('合同号') or '').strip() == contract_no.strip()):
            return ExecutionResult(False, dry_run, f'未在委托表中找到合同号 {contract_no}', [])

        cancel_aid = self._aid("cancel_btn", 1994)
        btn_hwnd = _find_child_by_aid(acct_hwnd, cancel_aid)
        if btn_hwnd is None:
            raise WH6SafetyError(f'未找到撤单按钮 ({cancel_aid})')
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
                        return ExecutionResult(False, dry_run, dec.reason, list(dlg.body_texts))
                if dialog_hwnd is not None:
                    break
            time.sleep(0.05)
        if dialog_hwnd is None:
            # Check whether WH6 canceled/filled without popping a confirmation dialog
            snap_after = read_account_snapshot(pid, account_hwnd=acct_hwnd)
            row_after = next(
                (r for r in (snap_after.orders or []) if (r.get('合同号') or '').strip() == contract_no.strip()),
                None,
            )
            status_after = str((row_after or {}).get('状态') or '').strip()
            filled_qty = self._parse_row_filled_qty(row_after)
            parsed_status = parse_wh6_order_status(status_after)
            if parsed_status == OrderStatus.CANCELED:
                return ExecutionResult(
                    True,
                    dry_run,
                    'CANCELED',
                    [],
                    reconciled_status=status_after,
                    filled_quantity=filled_qty,
                )
            if parsed_status == OrderStatus.FILLED:
                return ExecutionResult(
                    False,
                    dry_run,
                    f'FILLED:{status_after}',
                    [],
                    reconciled_status=status_after,
                    filled_quantity=filled_qty,
                )
            if parsed_status == OrderStatus.REJECTED:
                return ExecutionResult(
                    False,
                    dry_run,
                    f'CANCEL_REJECTED:{status_after}',
                    [],
                    reconciled_status=status_after,
                    filled_quantity=filled_qty,
                )
            return ExecutionResult(
                False,
                dry_run,
                'UNKNOWN',
                [],
                reconciled_status=status_after or None,
                filled_quantity=filled_qty,
            )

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
        return self._reconcile_cancel_status(
            pid,
            acct_hwnd,
            contract_no,
            texts=texts,
            dry_run=False,
        )
