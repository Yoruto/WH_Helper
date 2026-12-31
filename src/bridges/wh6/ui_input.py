"""Low-level Win32, UIA, IME, clipboard, focus, and list-row input primitives for WH6."""

from __future__ import annotations

import ctypes
import time
from typing import Any

import comtypes.client
import win32api
import win32con
import win32gui
import win32process

from bridges.wh6.guard import WH6SafetyError, read_window_text
from bridges.wh6.rpa_preflight import get_bounded_uia
from bridges.wh6.ui_tree import collect_dialogs, collect_visible_windows
from bridges.wh6.window import restore_and_focus

_WM_INPUTLANGCHANGEREQUEST = 0x0050
_EN_US_HKL = 0x04090409
_INPUT_KEYBOARD = 1
_KEYEVENTF_KEYUP = 0x0002
_KEYEVENTF_UNICODE = 0x0004


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_ulong),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_ushort),
        ("wScan", ctypes.c_ushort),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_ulong),
        ("union", _INPUT_UNION),
    ]


def _send_unicode_char(hwnd: int, ch: str) -> None:
    code = ord(ch)
    down = _INPUT(type=_INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(0, code, _KEYEVENTF_UNICODE, 0, None)))
    up = _INPUT(
        type=_INPUT_KEYBOARD,
        union=_INPUT_UNION(ki=_KEYBDINPUT(0, code, _KEYEVENTF_UNICODE | _KEYEVENTF_KEYUP, 0, None)),
    )
    arr = (_INPUT * 2)(down, up)
    ctypes.WinDLL("user32").SendInput(2, arr, ctypes.sizeof(_INPUT))


def _get_uia():
    return get_bounded_uia()


def _find_child_by_aid(account_hwnd: int, aid: int) -> int | None:
    visible_match: int | None = None
    hidden_match: int | None = None

    def _cb(hwnd: int, _: Any) -> bool:
        nonlocal visible_match, hidden_match
        try:
            if win32gui.GetDlgCtrlID(hwnd) == aid:
                if win32gui.IsWindowVisible(hwnd):
                    visible_match = hwnd
                    return False
                if hidden_match is None:
                    hidden_match = hwnd
        except win32gui.error:
            pass
        return True

    win32gui.EnumChildWindows(account_hwnd, _cb, None)
    return visible_match if visible_match is not None else hidden_match


def _resolve_table_hwnd(table: Any, account_hwnd: int, table_aid: int, pid: int) -> int | None:
    """Resolve the visible Win32 SysListView32 HWND matching a UIA table element (handles duplicate IDs)."""
    try:
        nh = int(getattr(table, "CurrentNativeWindowHandle", 0) or 0)
        if nh > 0 and _is_window_usable(nh):
            if win32process.GetWindowThreadProcessId(nh)[1] == pid:
                return nh
    except Exception:
        pass
    fallback = _find_child_by_aid(account_hwnd, table_aid)
    if fallback is not None and _is_window_usable(fallback):
        return fallback
    return None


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
        raise WH6SafetyError(f"WH6 窗口消息超时或失败 (hwnd={hwnd}, msg={msg}): {exc}") from exc


def _read_control_text(hwnd: int) -> str:
    length = _send_message_timeout(hwnd, win32con.WM_GETTEXTLENGTH, 0, 0)
    if length <= 0:
        return ""
    import ctypes

    buf = ctypes.create_unicode_buffer(length + 2)
    _send_message_timeout(hwnd, win32con.WM_GETTEXT, len(buf), buf)
    return buf.value.strip()


def _is_window_usable(hwnd: int | None) -> bool:
    if not hwnd:
        return False
    try:
        return bool(win32gui.IsWindow(hwnd) and win32gui.IsWindowVisible(hwnd) and not win32gui.IsIconic(hwnd))
    except win32gui.error:
        return False


def _foreground_belongs_to_pid(pid: int) -> bool:
    try:
        fg = win32gui.GetForegroundWindow()
        if not fg:
            return False
        return win32process.GetWindowThreadProcessId(fg)[1] == pid
    except Exception:
        return False


def _ensure_input_focus(pid: int, account_hwnd: int, target_hwnd: int) -> bool:
    """Verify foreground/focus belongs to WH6 before emitting any global keyboard or paste input."""
    if not _is_window_usable(account_hwnd):
        return False
    try:
        if not win32gui.IsWindow(target_hwnd):
            return False
    except win32gui.error:
        return False
    if not _foreground_belongs_to_pid(pid):
        try:
            restore_and_focus(account_hwnd)
        except Exception:
            return False
        if not _foreground_belongs_to_pid(pid):
            return False
    return bool(_focus_child_by_click(target_hwnd) and _foreground_belongs_to_pid(pid))


def _send_escape_if_focused(pid: int | None) -> None:
    if pid is not None and not _foreground_belongs_to_pid(pid):
        return
    win32api.keybd_event(win32con.VK_ESCAPE, 0, 0, 0)
    win32api.keybd_event(win32con.VK_ESCAPE, 0, win32con.KEYEVENTF_KEYUP, 0)


def _get_clipboard_sequence_number() -> int | None:
    try:
        return int(ctypes.WinDLL("user32").GetClipboardSequenceNumber())
    except Exception:
        return None


def _point_belongs_to_pid(x: int, y: int, pid: int) -> bool:
    try:
        hit = win32gui.WindowFromPoint((int(x), int(y)))
        if not hit:
            return False
        return win32process.GetWindowThreadProcessId(hit)[1] == pid
    except Exception:
        return False


def _is_point_inside_hwnd(x: int, y: int, target_hwnd: int, expected_pid: int) -> bool:
    """Verify (x, y) resolves directly to `target_hwnd` (or its child) owned by `expected_pid`."""
    try:
        hit = win32gui.WindowFromPoint((int(x), int(y)))
        if not hit:
            return False
        if win32process.GetWindowThreadProcessId(hit)[1] != expected_pid:
            return False
        return bool(hit == target_hwnd or win32gui.IsChild(target_hwnd, hit))
    except Exception:
        return False


def _get_listview_safe_client_rect(table_hwnd: int) -> tuple[int, int, int, int] | None:
    """Return the visible interior screen rect of a SysListView32, excluding scrollbars and header."""
    try:
        c_left, c_top, c_right, c_bottom = win32gui.GetClientRect(table_hwnd)
        s_left, s_top = win32gui.ClientToScreen(table_hwnd, (int(c_left), int(c_top)))
        s_right, s_bottom = win32gui.ClientToScreen(table_hwnd, (int(c_right), int(c_bottom)))
    except Exception:
        return None
    # LVM_GETHEADER = 0x101F (integer-only cross-process safe message)
    try:
        hdr_hwnd = _send_message_timeout(table_hwnd, 0x101F, 0, 0)
        if hdr_hwnd and win32gui.IsWindow(hdr_hwnd) and win32gui.IsWindowVisible(hdr_hwnd):
            _hl, _ht, _hr, hdr_bottom = win32gui.GetWindowRect(hdr_hwnd)
            if hdr_bottom > s_top:
                s_top = int(hdr_bottom)
    except Exception:
        pass
    if s_right <= s_left or s_bottom <= s_top:
        return None
    return int(s_left), int(s_top), int(s_right), int(s_bottom)


def _focus_child_by_click(hwnd: int) -> bool:
    left, top, right, bottom = win32gui.GetWindowRect(hwnd)
    if right <= left or bottom <= top:
        return False
    cx = (left + right) // 2
    cy = (top + bottom) // 2
    try:
        target_pid = win32process.GetWindowThreadProcessId(hwnd)[1]
    except Exception:
        target_pid = 0
    if target_pid and not _point_belongs_to_pid(cx, cy, target_pid):
        try:
            root_hwnd = win32gui.GetAncestor(hwnd, win32con.GA_ROOT) or hwnd
            restore_and_focus(root_hwnd)
            time.sleep(0.06)
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)
            if right <= left or bottom <= top:
                return False
            cx = (left + right) // 2
            cy = (top + bottom) // 2
        except Exception:
            pass
    if target_pid and not _point_belongs_to_pid(cx, cy, target_pid):
        try:
            if win32gui.GetClassName(hwnd) == "Button":
                _click_hwnd(hwnd)
                time.sleep(0.05)
                return True
        except Exception:
            pass
        # Never fall through and click an occluding window/taskbar on non-Button controls.
        return False
    win32api.SetCursorPos((cx, cy))
    time.sleep(0.03)
    win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
    time.sleep(0.05)
    win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
    time.sleep(0.05)
    return True


def _set_via_uia_value(
    hwnd: int,
    text: str,
    *,
    press_enter: bool = False,
    pid: int | None = None,
    account_hwnd: int | None = None,
) -> bool:
    """Set control value via UIA ValuePattern.SetValue (verified on WH6 1001/1974/1976)."""
    try:
        uia, client = _get_uia()
        el = client.ElementFromHandle(hwnd)
        pat = el.GetCurrentPattern(uia.UIA_ValuePatternId)
        if not pat:
            return False
        val_pat = pat.QueryInterface(uia.IUIAutomationValuePattern)
        if pid is not None and account_hwnd is not None:
            if not _ensure_input_focus(pid, account_hwnd, hwnd):
                return False
        else:
            _focus_child_by_click(hwnd)
        val_pat.SetValue(text)
        if press_enter:
            if pid is not None and not _foreground_belongs_to_pid(pid):
                return False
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
        if win32gui.GetClassName(hwnd) == "#32770" and (allow_empty_title or read_window_text(hwnd).strip()):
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
        if cls == "Button" and txt:
            buttons[txt] = hwnd
        return True

    win32gui.EnumChildWindows(dialog_hwnd, _cb, None)
    return texts, buttons


def _read_uia_item_row(uia: Any, client: Any, item: Any, headers: list[str]) -> dict[str, str] | None:
    children = item.FindAll(
        uia.TreeScope_Children,
        client.CreatePropertyCondition(uia.UIA_ControlTypePropertyId, uia.UIA_TextControlTypeId),
    )
    cells = [(children.GetElement(j).CurrentName or "").strip() for j in range(children.Length)] if children else []
    if not cells or any(c == "合计" for c in cells[:2]):
        return None
    return dict(zip(headers, cells)) if headers and len(cells) == len(headers) else {}


def _try_uia_select_item(uia: Any, item: Any) -> bool:
    try:
        sel_pat = item.GetCurrentPattern(uia.UIA_SelectionItemPatternId)
        if not sel_pat:
            return False
        sel_pat.QueryInterface(uia.IUIAutomationSelectionItemPattern).Select()
        time.sleep(0.08)
        return True
    except Exception:
        return False


def _select_list_row(pid: int, account_hwnd: int, table_aid: int, predicate) -> bool:
    """Safely scroll to and select a WH6 SysListView32 row without ever clicking outside the table."""
    uia, client = _get_uia()
    root = client.ElementFromHandle(account_hwnd)
    cond = client.CreatePropertyCondition(uia.UIA_AutomationIdPropertyId, str(table_aid))
    table = root.FindFirst(uia.TreeScope_Descendants, cond)
    if not table:
        return False
    table_hwnd = _resolve_table_hwnd(table, account_hwnd, table_aid, pid)
    if table_hwnd is None:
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
    headers = (
        [(headers_el.GetElement(i).CurrentName or "").strip() for i in range(headers_el.Length)] if headers_el else []
    )
    for i in range(items.Length):
        item = items.GetElement(i)
        row = _read_uia_item_row(uia, client, item, headers)
        if row is None or not predicate(row):
            continue

        # 1) Scroll target row into view via UIA ScrollItemPattern first, then integer-only LVM_ENSUREVISIBLE.
        scrolled = False
        try:
            scroll_pat = item.GetCurrentPattern(uia.UIA_ScrollItemPatternId)
            if scroll_pat:
                scroll_pat.QueryInterface(uia.IUIAutomationScrollItemPattern).ScrollIntoView()
                scrolled = True
                time.sleep(0.05)
        except Exception:
            pass

        def _compute_safe_click_pt(row_item: Any) -> tuple[int, int] | None:
            try:
                if bool(row_item.CurrentIsOffscreen):
                    return None
                rect = row_item.CurrentBoundingRectangle
            except Exception:
                return None
            safe_rect = _get_listview_safe_client_rect(table_hwnd)
            if safe_rect is None:
                return None
            ix1 = max(int(rect.left), safe_rect[0])
            iy1 = max(int(rect.top), safe_rect[1])
            ix2 = min(int(rect.right), safe_rect[2])
            iy2 = min(int(rect.bottom), safe_rect[3])
            if ix2 <= ix1 or iy2 <= iy1:
                return None
            cx = (ix1 + ix2) // 2
            cy = (iy1 + iy2) // 2
            if not _is_point_inside_hwnd(cx, cy, table_hwnd, pid):
                return None
            return cx, cy

        click_pt = _compute_safe_click_pt(item)
        if click_pt is None:
            # LVM_GETITEMCOUNT = 0x1004, LVM_ENSUREVISIBLE = 0x1013 (both integer-only, zero pointer risk).
            try:
                lvm_count = _send_message_timeout(table_hwnd, 0x1004, 0, 0)
                if lvm_count == items.Length:
                    _send_message_timeout(table_hwnd, 0x1013, i, 0)
                    scrolled = True
                    time.sleep(0.05)
                    click_pt = _compute_safe_click_pt(item)
            except Exception:
                pass

        # 2) Re-verify row identity after scrolling to prevent selecting a shifted row during live fills.
        if scrolled:
            recheck_row = _read_uia_item_row(uia, client, item, headers)
            if recheck_row is None or not predicate(recheck_row):
                return False

        # 3) Bounded click strictly inside safe client rect & verified owned by table_hwnd/pid.
        if click_pt is not None:
            cx, cy = click_pt
            win32api.SetCursorPos((cx, cy))
            win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, cx, cy, 0, 0)
            win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, cx, cy, 0, 0)
            time.sleep(0.1)
            return True

        # 4) Fallback: strictly in-process UIA SelectionItemPattern.Select() (no cursor move / no blind click).
        return _try_uia_select_item(uia, item)
    return False


def _read_selected_list_row(pid: int, account_hwnd: int, table_aid: int) -> dict[str, str] | None:
    """Read the currently selected row dict from a WH6 SysListView32 table via UIA or Win32 LVM fallback."""
    try:
        uia, client = _get_uia()
        root = client.ElementFromHandle(account_hwnd)
        cond = client.CreatePropertyCondition(uia.UIA_AutomationIdPropertyId, str(table_aid))
        table = root.FindFirst(uia.TreeScope_Descendants, cond)
        if not table:
            return None
        items = table.FindAll(
            uia.TreeScope_Children,
            client.CreatePropertyCondition(uia.UIA_ControlTypePropertyId, uia.UIA_ListItemControlTypeId),
        )
        if not items:
            return None
        headers_el = table.FindAll(
            uia.TreeScope_Descendants,
            client.CreatePropertyCondition(uia.UIA_ControlTypePropertyId, uia.UIA_HeaderItemControlTypeId),
        )
        headers = (
            [(headers_el.GetElement(i).CurrentName or "").strip() for i in range(headers_el.Length)]
            if headers_el
            else []
        )

        def _item_to_row(item_obj: Any) -> dict[str, str] | None:
            children = item_obj.FindAll(
                uia.TreeScope_Children,
                client.CreatePropertyCondition(uia.UIA_ControlTypePropertyId, uia.UIA_TextControlTypeId),
            )
            cells = (
                [(children.GetElement(j).CurrentName or "").strip() for j in range(children.Length)] if children else []
            )
            if not cells or any(c == "合计" for c in cells[:2]):
                return None
            return dict(zip(headers, cells)) if headers and len(cells) == len(headers) else {}

        for i in range(items.Length):
            item = items.GetElement(i)
            try:
                pat = item.GetCurrentPattern(uia.UIA_SelectionItemPatternId)
                if not pat:
                    continue
                sel = pat.QueryInterface(uia.IUIAutomationSelectionItemPattern)
                if not sel.CurrentIsSelected:
                    continue
            except Exception:
                continue
            row = _item_to_row(item)
            if row is not None:
                return row

        # Targeted Win32 SysListView32 fallback: LVM_GETNEXTITEM (0x100C) + LVNI_SELECTED (0x0002)
        table_hwnd = _resolve_table_hwnd(table, account_hwnd, table_aid, pid)
        if table_hwnd is not None:
            sel_idx = _send_message_timeout(table_hwnd, 0x100C, -1, 0x0002)
            if 0 <= sel_idx < items.Length:
                return _item_to_row(items.GetElement(sel_idx))
    except Exception:
        return None
    return None
