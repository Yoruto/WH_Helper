"""Read-only UIA state reader for WH6 simulation main & account windows."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
import logging
import threading
import time
from typing import Any, Sequence

import comtypes
import comtypes.client
import win32api
import win32con
import win32gui
import win32process

from bridges.wh6.guard import (
    WH6ProcessInfo,
    WH6SafetyError,
    parse_main_caption_funds,
    read_window_text,
    verify_simulation_process,
)
from bridges.wh6.rpa_preflight import get_bounded_uia
from bridges.wh6.ui_input import _send_message_timeout
from bridges.wh6.ui_tree.schema import WH6UIMap, load_ui_map
from bridges.wh6.window import ensure_account_window, find_account_window, restore_and_focus

_BEIJING = timezone(timedelta(hours=8))
_logger = logging.getLogger("wh_helper.wh6_reader")
_LVM_GETITEMCOUNT = 0x1004

_UIA_LOCAL = threading.local()
_FILTER_PROBE_LOCAL = threading.local()
_UI_MAP: WH6UIMap | None = None
_UPPER_TAB_X_CACHE: dict[tuple[int, int, str], int] = {}
_UPPER_TAB_CTRL_ID = 1516


def _get_ui_map() -> WH6UIMap:
    global _UI_MAP
    if _UI_MAP is None:
        _UI_MAP = load_ui_map()
    return _UI_MAP


def _ctrl_id(ui_map: WH6UIMap, name: str, default: str) -> str:
    spec = ui_map.get_control("ACCOUNT_WINDOW", name)
    return spec.automation_id if spec and spec.automation_id else default


def _get_uia():
    """Return thread-local UIA module and client after initializing COM with bounded timeouts."""
    return get_bounded_uia()


@dataclass
class AccountSnapshot:
    captured_at: str
    process: WH6ProcessInfo
    funds: dict[str, Any]
    account_hwnd: int | None
    account_window_minimized: bool
    current_contract: str | None
    positions: list[dict[str, str]] | None
    orders: list[dict[str, str]] | None
    trades: list[dict[str, str]] | None
    positions_complete: bool = False
    orders_complete: bool = False
    trades_complete: bool = False
    orders_hwnd: int | None = None
    positions_lvm_count: int | None = None


def _build_cache_request(uia, client):
    cache = client.CreateCacheRequest()
    cache.TreeScope = uia.TreeScope_Subtree
    cache.TreeFilter = client.RawViewCondition
    for prop in (
        "ProcessId",
        "ControlType",
        "AutomationId",
        "Name",
        "IsOffscreen",
        "NativeWindowHandle",
        "IsValuePatternAvailable",
        "ValueValue",
    ):
        cache.AddProperty(getattr(uia, f"UIA_{prop}PropertyId"))
    return cache


def _query_listview_item_count(hwnd: int | None) -> int | None:
    """Query real SysListView32 row count via Win32 LVM_GETITEMCOUNT with SMTO_ABORTIFHUNG timeout."""
    if not hwnd or int(hwnd) <= 0:
        return None
    try:
        count = int(_send_message_timeout(int(hwnd), _LVM_GETITEMCOUNT, 0, 0, timeout_ms=1000))
    except Exception:
        return None
    return count if count >= 0 else None


def _extract_table(
    uia,
    table_el,
    *,
    expected_item_count: int | None = None,
    table_label: str = "",
) -> tuple[list[dict[str, str]] | None, bool]:
    """Extract rows from a cached UIA List (SysListView32) excluding '合计' summary rows.

    Returns ``(rows, complete)`` so callers can distinguish unreadable/unrendered/truncated tables
    (``(None, False)``) from verified empty tables (``([], True)``).
    """
    headers: list[str] = []
    rows: list[dict[str, str]] = []
    list_item_count = 0

    children = table_el.GetCachedChildren()
    if not children:
        return None, False

    for i in range(children.Length):
        child = children.GetElement(i)
        ctype = child.CachedControlType
        if ctype == uia.UIA_HeaderControlTypeId:
            h_children = child.GetCachedChildren()
            if h_children:
                for j in range(h_children.Length):
                    h_item = h_children.GetElement(j)
                    if h_item.CachedControlType == uia.UIA_HeaderItemControlTypeId:
                        headers.append((h_item.CachedName or "").strip())
        elif ctype == uia.UIA_ListItemControlTypeId:
            list_item_count += 1
            cells: list[str] = []
            r_children = child.GetCachedChildren()
            if r_children:
                for j in range(r_children.Length):
                    cell = r_children.GetElement(j)
                    cells.append((cell.CachedName or "").strip())
            if not cells:
                item_name = (child.CachedName or "").strip()
                if item_name:
                    cells = [item_name]
            if not cells:
                # Unpopulated ListItem cell text indicates mid-refresh rendering; never mark complete.
                return None, False
            if any(c.startswith("合计") for c in cells[:2]):
                continue
            if headers and len(cells) == len(headers):
                rows.append(dict(zip(headers, cells)))
            else:
                # Mismatched cell/header count means unrendered or shifted columns; never mark complete.
                return None, False
    # A valid SysListView32 exposes column headers even when empty; missing headers + no rows means unrendered.
    if not headers and not rows:
        return None, False
    if expected_item_count is not None and expected_item_count >= 0 and list_item_count != expected_item_count:
        _logger.warning(
            "WH6 table %s LVM_GETITEMCOUNT mismatch: lvm=%s uia_items=%s data_rows=%s headers=%s",
            table_label or "?",
            expected_item_count,
            list_item_count,
            len(rows),
            len(headers),
        )
        return None, False
    return rows, True


def _walk_account_tree(uia, root_el, target_pid: int, ui_map: WH6UIMap | None = None) -> dict[str, Any]:
    umap = ui_map or _get_ui_map()
    contract_id = _ctrl_id(umap, "contract_edit", "1974")
    pos_id = _ctrl_id(umap, "positions_table", "2410")
    ord_id = _ctrl_id(umap, "orders_table", "2411")
    trd_id = _ctrl_id(umap, "trades_table", "2412")
    result: dict[str, Any] = {
        "current_contract": None,
        "positions": None,
        "orders": None,
        "trades": None,
        "positions_complete": False,
        "orders_complete": False,
        "trades_complete": False,
        "orders_hwnd": None,
        "positions_lvm_count": None,
    }
    stack = [root_el]
    while stack:
        el = stack.pop()
        if el.CachedProcessId != target_pid:
            continue
        aid = (el.CachedAutomationId or "").strip()
        ctype = el.CachedControlType
        offscreen = bool(el.CachedIsOffscreen)

        if aid == contract_id and ctype == uia.UIA_ComboBoxControlTypeId and not offscreen:
            try:
                val = el.GetCachedPropertyValue(uia.UIA_ValueValuePropertyId)
                if isinstance(val, str):
                    result["current_contract"] = val.strip() or None
            except comtypes.COMError:
                pass
        elif aid == pos_id and ctype == uia.UIA_ListControlTypeId and not offscreen:
            try:
                pos_hwnd = int(el.CachedNativeWindowHandle or 0)
            except Exception:
                pos_hwnd = 0
            lvm_count = _query_listview_item_count(pos_hwnd) if pos_hwnd > 0 else None
            rows, complete = _extract_table(
                uia,
                el,
                expected_item_count=lvm_count,
                table_label=pos_id,
            )
            if complete or not result["positions_complete"]:
                result["positions"] = rows
                result["positions_complete"] = complete
                if lvm_count is not None:
                    result["positions_lvm_count"] = lvm_count
        elif aid == ord_id and ctype == uia.UIA_ListControlTypeId and not offscreen:
            try:
                ord_hwnd = int(el.CachedNativeWindowHandle or 0)
            except Exception:
                ord_hwnd = 0
            ord_lvm_count = _query_listview_item_count(ord_hwnd) if ord_hwnd > 0 else None
            rows, complete = _extract_table(
                uia,
                el,
                expected_item_count=ord_lvm_count,
                table_label=ord_id,
            )
            # WH6 ACCOUNT_WINDOW exposes two aid=2411 SysListView32 controls (hidden sub-dialog + main list);
            # never let a headerless hidden copy overwrite a complete table.
            if complete or not result["orders_complete"]:
                result["orders"] = rows
                result["orders_complete"] = complete
                if ord_hwnd > 0:
                    result["orders_hwnd"] = ord_hwnd
        elif aid == trd_id and ctype == uia.UIA_ListControlTypeId and not offscreen:
            try:
                trd_hwnd = int(el.CachedNativeWindowHandle or 0)
            except Exception:
                trd_hwnd = 0
            trd_lvm_count = _query_listview_item_count(trd_hwnd) if trd_hwnd > 0 else None
            rows, complete = _extract_table(
                uia,
                el,
                expected_item_count=trd_lvm_count,
                table_label=trd_id,
            )
            if complete or not result["trades_complete"]:
                result["trades"] = rows
                result["trades_complete"] = complete

        children = el.GetCachedChildren()
        if children:
            for idx in range(children.Length - 1, -1, -1):
                stack.append(children.GetElement(idx))
    return result


def parse_orders_filter_menu_items(items: Sequence[tuple[str, bool]]) -> str | None:
    """Map WH6 2411 context-menu ``(text, checked)`` pairs to ``ALL``/``CANCELABLE``/``CANCELED`` or None."""
    for text, checked in items:
        if not checked:
            continue
        label = (text or "").strip()
        if label == "显示全部":
            return "ALL"
        if label == "显示可撤":
            return "CANCELABLE"
        if label == "显示已撤":
            return "CANCELED"
    return None


def _is_verified_orders_filter_menu(items: Sequence[tuple[int, str, bool]]) -> int | None:
    """Verify the menu is a WH6 2411 orders filter menu and return the unique index of '显示全部'."""
    labels = [(idx, (text or "").strip()) for idx, text, _ in items]
    all_indices = [idx for idx, label in labels if label == "显示全部"]
    if len(all_indices) != 1:
        return None
    label_set = {label for _, label in labels}
    if not (label_set & {"显示可撤", "显示已撤"}):
        return None
    return all_indices[0]


def _find_owned_popup_menu(expected_pid: int | None, expected_tid: int | None = None) -> int | None:
    """Locate a visible Win32 '#32768' popup menu verified to belong to expected_pid."""
    candidates: list[tuple[int, int]] = []

    def _enum_cb(hwnd: int, _extra: Any) -> bool:
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            if win32gui.GetClassName(hwnd) != "#32768":
                return True
            tid, pid = win32process.GetWindowThreadProcessId(hwnd)
            if expected_pid is not None and pid != expected_pid:
                return True
            candidates.append((hwnd, tid))
        except Exception:
            pass
        return True

    try:
        win32gui.EnumWindows(_enum_cb, None)
    except Exception:
        return None
    if not candidates:
        return None
    if expected_tid is not None:
        for hwnd, tid in candidates:
            if tid == expected_tid:
                return hwnd
    return candidates[0][0]


def _read_popup_menu_entries(
    menu_hwnd: int,
) -> tuple[int, list[tuple[int, str, bool]]] | tuple[None, list[tuple[int, str, bool]]]:
    """Read (index, text, checked) entries from a verified Win32 '#32768' popup menu."""
    # MN_GETHMENU = 0x01E1
    hmenu = _send_message_timeout(menu_hwnd, 0x01E1, 0, 0, timeout_ms=2000)
    if not hmenu:
        return None, []
    user32 = ctypes.windll.user32
    count = win32gui.GetMenuItemCount(hmenu)
    entries: list[tuple[int, str, bool]] = []
    for idx in range(count):
        state = win32gui.GetMenuState(hmenu, idx, win32con.MF_BYPOSITION)
        checked = bool(state & win32con.MF_CHECKED)
        buf = ctypes.create_unicode_buffer(256)
        user32.GetMenuStringW(hmenu, idx, buf, 256, win32con.MF_BYPOSITION)
        if buf.value:
            entries.append((idx, buf.value, checked))
    return int(hmenu), entries


def _dismiss_verified_menu() -> None:
    try:
        win32api.keybd_event(win32con.VK_ESCAPE, 0, 0, 0)
        win32api.keybd_event(win32con.VK_ESCAPE, 0, win32con.KEYEVENTF_KEYUP, 0)
        time.sleep(0.05)
    except Exception:
        pass


def get_last_filter_probe_reason() -> str:
    """Return the reason code from the most recent WH6 2411 filter probe on this thread."""
    return str(getattr(_FILTER_PROBE_LOCAL, "last_reason", "") or "")


def _set_filter_probe_reason(reason: str) -> None:
    _FILTER_PROBE_LOCAL.last_reason = reason


def _capture_user_focus_and_cursor() -> tuple[int | None, tuple[int, int] | None]:
    prev_fg: int | None = None
    prev_cursor: tuple[int, int] | None = None
    try:
        fg = int(win32gui.GetForegroundWindow() or 0)
        prev_fg = fg if fg > 0 else None
    except Exception:
        prev_fg = None
    try:
        pos = win32api.GetCursorPos()
        prev_cursor = (int(pos[0]), int(pos[1]))
    except Exception:
        prev_cursor = None
    return prev_fg, prev_cursor


_NON_RESTORABLE_FG_CLASSES = frozenset(
    {
        "WindowsWidgets",
        "Shell_TrayWnd",
        "Shell_SecondaryTrayWnd",
        "TopLevelWindowForOverflowXamlIsland",
        "TaskListThumbnailWnd",
        "NotifyIconOverflowWindow",
        "MultitaskingViewFrame",
        "ForegroundStaging",
    }
)


def _is_non_restorable_shell_window(hwnd: int) -> bool:
    """Return True for transient Windows shell/Widgets overlays that must not steal focus back."""
    try:
        cls = win32gui.GetClassName(hwnd)
        if cls in _NON_RESTORABLE_FG_CLASSES:
            return True
        if cls == "Windows.UI.Core.CoreWindow":
            title = read_window_text(hwnd).strip()
            if title in {"小组件", "Widgets"}:
                return True
    except Exception:
        return False
    return False


def _restore_user_focus_and_cursor(
    prev_fg: int | None,
    prev_cursor: tuple[int, int] | None,
) -> None:
    if prev_cursor is not None:
        try:
            win32api.SetCursorPos(prev_cursor)
        except Exception:
            pass
    if prev_fg is not None:
        try:
            if (
                win32gui.IsWindow(prev_fg)
                and win32gui.IsWindowVisible(prev_fg)
                and not _is_non_restorable_shell_window(prev_fg)
            ):
                cur_fg = int(win32gui.GetForegroundWindow() or 0)
                if cur_fg != prev_fg:
                    restore_and_focus(prev_fg)
        except Exception:
            pass


def _is_point_owned_by_pid(x: int, y: int, expected_pid: int) -> bool:
    try:
        pt_hwnd = int(win32gui.WindowFromPoint((int(x), int(y))) or 0)
        if not pt_hwnd:
            return False
        _tid, pt_pid = win32process.GetWindowThreadProcessId(pt_hwnd)
        return pt_pid == expected_pid
    except Exception:
        return False


def _pick_unoccluded_orders_point(
    rect: tuple[int, int, int, int],
    expected_pid: int,
) -> tuple[int, int] | None:
    left, top, right, bottom = rect
    candidates = [
        (min(right - 40, left + 150), min(bottom - 50, top + 120)),
        ((left + right) // 2, min(bottom - 50, max(top + 60, (top + bottom) // 2))),
        (min(right - 40, left + 80), min(bottom - 50, top + 70)),
    ]
    seen: set[tuple[int, int]] = set()
    for rx, ry in candidates:
        pt = (int(rx), int(ry))
        if pt in seen:
            continue
        seen.add(pt)
        if left < pt[0] < right and top < pt[1] < bottom and _is_point_owned_by_pid(pt[0], pt[1], expected_pid):
            return pt
    return None


def _open_orders_context_menu(
    orders_hwnd: int,
    *,
    acct_hwnd: int | None = None,
    expected_pid: int | None = None,
) -> tuple[int | None, int | None]:
    """Right-click the verified, unoccluded 2411 orders list body and return (menu_hwnd, owner_pid)."""
    if not orders_hwnd or not win32gui.IsWindow(orders_hwnd) or not win32gui.IsWindowVisible(orders_hwnd):
        _set_filter_probe_reason("NO_ORDERS_HWND")
        return None, None
    try:
        orders_tid, orders_pid = win32process.GetWindowThreadProcessId(orders_hwnd)
    except Exception:
        _set_filter_probe_reason("NO_ORDERS_HWND")
        return None, None
    if expected_pid is not None and orders_pid != expected_pid:
        _set_filter_probe_reason("PID_MISMATCH")
        return None, None
    left, top, right, bottom = win32gui.GetWindowRect(orders_hwnd)
    if right - left < 80 or bottom - top < 80:
        _set_filter_probe_reason("RECT_TOO_SMALL")
        return None, None
    fg = acct_hwnd or win32gui.GetParent(orders_hwnd)
    if fg:
        prev_fg_before_focus = 0
        try:
            prev_fg_before_focus = int(win32gui.GetForegroundWindow() or 0)
        except Exception:
            prev_fg_before_focus = 0
        try:
            restore_and_focus(fg)
        except Exception:
            _set_filter_probe_reason("FOREGROUND_BLOCKED")
            return None, None
        # Allow shell overlays (e.g. Windows 11 Widgets slide-out ~130-170ms) to finish closing.
        time.sleep(0.18 if prev_fg_before_focus != fg else 0.06)
    try:
        cur_fg = int(win32gui.GetForegroundWindow() or 0)
        if cur_fg:
            _fg_tid, cur_fg_pid = win32process.GetWindowThreadProcessId(cur_fg)
            if cur_fg_pid != orders_pid:
                _set_filter_probe_reason("FOREGROUND_BLOCKED")
                return None, None
        else:
            _set_filter_probe_reason("FOREGROUND_BLOCKED")
            return None, None
    except Exception:
        _set_filter_probe_reason("FOREGROUND_BLOCKED")
        return None, None

    target_pt = _pick_unoccluded_orders_point((left, top, right, bottom), orders_pid)
    if target_pt is None:
        _set_filter_probe_reason("OCCLUDED")
        return None, None
    rx, ry = target_pt
    win32api.SetCursorPos((rx, ry))
    win32api.mouse_event(win32con.MOUSEEVENTF_RIGHTDOWN, rx, ry, 0, 0)
    win32api.mouse_event(win32con.MOUSEEVENTF_RIGHTUP, rx, ry, 0, 0)
    time.sleep(0.25)
    menu_hwnd = _find_owned_popup_menu(orders_pid, orders_tid)
    if not menu_hwnd:
        _set_filter_probe_reason("MENU_NOT_FOUND")
    return menu_hwnd, orders_pid


def probe_orders_filter_mode(
    orders_hwnd: int,
    *,
    acct_hwnd: int | None = None,
    expected_pid: int | None = None,
) -> str | None:
    """Read-only on-demand probe of WH6 2411 filter checkmark via verified Win32 MN_GETHMENU."""
    depth = int(getattr(_FILTER_PROBE_LOCAL, "focus_depth", 0) or 0)
    prev_fg: int | None = None
    prev_cursor: tuple[int, int] | None = None
    if depth == 0:
        prev_fg, prev_cursor = _capture_user_focus_and_cursor()
    _FILTER_PROBE_LOCAL.focus_depth = depth + 1
    menu_hwnd: int | None = None
    try:
        menu_hwnd, _owner_pid = _open_orders_context_menu(
            orders_hwnd,
            acct_hwnd=acct_hwnd,
            expected_pid=expected_pid,
        )
        if not menu_hwnd:
            return None
        _hmenu, entries = _read_popup_menu_entries(menu_hwnd)
        if not entries:
            _set_filter_probe_reason("EMPTY_MENU")
            return None
        mode = parse_orders_filter_menu_items([(text, checked) for _, text, checked in entries])
        _set_filter_probe_reason("OK" if mode is not None else "UNVERIFIED_MENU")
        return mode
    except Exception as exc:
        _set_filter_probe_reason(f"EXCEPTION:{type(exc).__name__}")
        return None
    finally:
        # Never send VK_ESCAPE unless a popup menu verified to belong to the target WH6 PID was opened.
        if menu_hwnd:
            _dismiss_verified_menu()
        _FILTER_PROBE_LOCAL.focus_depth = depth
        if depth == 0:
            _restore_user_focus_and_cursor(prev_fg, prev_cursor)


def ensure_orders_filter_all(
    orders_hwnd: int,
    *,
    acct_hwnd: int | None = None,
    expected_pid: int | None = None,
) -> tuple[str | None, bool]:
    """Probe WH6 2411 filter mode and click verified '显示全部' menu item when filtered.

    Returns ``(verified_mode, switched)``. Never clicks unverified menus or sends ESC to
    foreign windows; always re-probes after clicking to confirm the checkmark moved to '显示全部'.
    """
    depth = int(getattr(_FILTER_PROBE_LOCAL, "focus_depth", 0) or 0)
    prev_fg: int | None = None
    prev_cursor: tuple[int, int] | None = None
    if depth == 0:
        prev_fg, prev_cursor = _capture_user_focus_and_cursor()
    _FILTER_PROBE_LOCAL.focus_depth = depth + 1
    menu_hwnd: int | None = None
    clicked = False
    owner_pid: int | None = None
    try:
        menu_hwnd, owner_pid = _open_orders_context_menu(
            orders_hwnd,
            acct_hwnd=acct_hwnd,
            expected_pid=expected_pid,
        )
        if not menu_hwnd:
            return None, False
        hmenu, entries = _read_popup_menu_entries(menu_hwnd)
        if not hmenu or not entries:
            _set_filter_probe_reason("EMPTY_MENU")
            return None, False
        current_mode = parse_orders_filter_menu_items([(text, checked) for _, text, checked in entries])
        if current_mode == "ALL":
            _set_filter_probe_reason("OK")
            return "ALL", False
        target_idx = _is_verified_orders_filter_menu(entries)
        if target_idx is None:
            _set_filter_probe_reason("UNVERIFIED_MENU")
            return current_mode, False
        rect = wintypes.RECT()
        user32 = ctypes.windll.user32
        ok_rect = bool(user32.GetMenuItemRect(0, hmenu, target_idx, ctypes.byref(rect)))
        if not ok_rect:
            _set_filter_probe_reason("RECT_FAILED")
            return current_mode, False
        m_left, m_top, m_right, m_bottom = win32gui.GetWindowRect(menu_hwnd)
        if (
            rect.right <= rect.left
            or rect.bottom <= rect.top
            or rect.left < m_left
            or rect.right > m_right
            or rect.top < m_top
            or rect.bottom > m_bottom
        ):
            _set_filter_probe_reason("RECT_FAILED")
            return current_mode, False
        cx = (rect.left + rect.right) // 2
        cy = (rect.top + rect.bottom) // 2
        if owner_pid is not None and not _is_point_owned_by_pid(cx, cy, owner_pid):
            _set_filter_probe_reason("OCCLUDED")
            return current_mode, False
        win32api.SetCursorPos((cx, cy))
        win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, cx, cy, 0, 0)
        win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, cx, cy, 0, 0)
        clicked = True
        time.sleep(0.15)
    except Exception as exc:
        _set_filter_probe_reason(f"EXCEPTION:{type(exc).__name__}")
        return None, False
    finally:
        if menu_hwnd and not clicked:
            _dismiss_verified_menu()
            _FILTER_PROBE_LOCAL.focus_depth = depth
            if depth == 0:
                _restore_user_focus_and_cursor(prev_fg, prev_cursor)

    # Read back the checkmark in a fresh verified probe to confirm the switch took effect.
    try:
        verified_mode = probe_orders_filter_mode(orders_hwnd, acct_hwnd=acct_hwnd, expected_pid=owner_pid)
        if verified_mode == "ALL":
            _set_filter_probe_reason("OK")
        elif not get_last_filter_probe_reason():
            _set_filter_probe_reason("SWITCH_FAILED")
        return verified_mode, verified_mode == "ALL"
    finally:
        _FILTER_PROBE_LOCAL.focus_depth = depth
        if depth == 0:
            _restore_user_focus_and_cursor(prev_fg, prev_cursor)


def _find_upper_tab_hwnd(acct_hwnd: int, expected_pid: int) -> int | None:
    """Locate the WH6 account window's CCustomTabCtrl (aid=1516) verified to belong to expected_pid."""
    found: list[int] = []

    def _cb(ch: int, _extra: Any) -> bool:
        try:
            if win32gui.GetDlgCtrlID(ch) != _UPPER_TAB_CTRL_ID:
                return True
            if not win32gui.IsWindowVisible(ch):
                return True
            _tid, ch_pid = win32process.GetWindowThreadProcessId(ch)
            if ch_pid != expected_pid:
                return True
            found.append(ch)
            return False
        except Exception:
            return True

    try:
        win32gui.EnumChildWindows(acct_hwnd, _cb, None)
    except Exception:
        return None
    return found[0] if found else None


def _send_bg_tab_click(tab_hwnd: int, cx: int, cy: int) -> None:
    """Send a background WM_LBUTTONDOWN/UP directly to CCustomTabCtrl without stealing focus or cursor."""
    lparam = win32api.MAKELONG(int(cx), int(cy))
    _send_message_timeout(tab_hwnd, win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, lparam, timeout_ms=2000)
    time.sleep(0.03)
    _send_message_timeout(tab_hwnd, win32con.WM_LBUTTONUP, 0, lparam, timeout_ms=2000)


def _switch_upper_tab_bg(
    uia: Any,
    client: Any,
    acct_hwnd: int,
    pid: int,
    target: str,
) -> tuple[bool, dict[str, Any] | None]:
    """Background-switch WH6 account upper tab (aid=1516) to 'TRADES' (2412) or 'POSITIONS' (2410)."""
    tab_hwnd = _find_upper_tab_hwnd(acct_hwnd, pid)
    if not tab_hwnd:
        return False, None
    try:
        left, top, right, bottom = win32gui.GetWindowRect(tab_hwnd)
    except Exception:
        return False, None
    width = right - left
    height = bottom - top
    if width < 80 or height < 10:
        return False, None
    cy = max(1, height // 2)
    cache_key = (width, height, target)
    candidates: list[int] = []
    cached = _UPPER_TAB_X_CACHE.get(cache_key)
    if cached is not None:
        candidates.append(cached)
    if target == "TRADES":
        raw_xs = (round(height * 3.5), round(height * 4.2), 85, 105, 70, 125)
    else:
        raw_xs = (min(30, max(10, round(height * 1.25))), 20, 40)
    for x in raw_xs:
        clamped = max(4, min(width - 4, int(x)))
        if clamped not in candidates:
            candidates.append(clamped)

    for cx in candidates:
        try:
            _send_bg_tab_click(tab_hwnd, cx, cy)
            time.sleep(0.18)
            cache = _build_cache_request(uia, client)
            root_el = client.ElementFromHandleBuildCache(acct_hwnd, cache)
            if root_el.CachedProcessId != pid:
                continue
            parsed = _walk_account_tree(uia, root_el, pid)
            if target == "TRADES" and parsed.get("trades_complete"):
                _UPPER_TAB_X_CACHE[cache_key] = cx
                return True, parsed
            if target == "POSITIONS" and parsed.get("positions_complete"):
                _UPPER_TAB_X_CACHE[cache_key] = cx
                return True, parsed
        except (comtypes.COMError, OSError):
            continue
    return False, None


def read_account_snapshot(
    pid: int | None = None,
    *,
    account_hwnd: int | None = None,
    expected_account: str | None = None,
    auto_recover_window: bool = True,
    include_trades: bool = False,
    auto_restore_positions_tab: bool = False,
) -> AccountSnapshot:
    """Read current funds, contract, positions, orders, and trades from a verified WH6 simulation terminal.

    When ``include_trades=True``, performs a background-only Win32 click on ``CCustomTabCtrl (aid=1516)``
    to read 2412 (trades) and immediately restores 2410 (positions) without stealing foreground focus or
    moving the mouse cursor. When ``auto_restore_positions_tab=True`` (and ``include_trades=False``),
    only switches back to 2410 if the upper tab is proven to be sitting on 2412 (``trades_complete`` is
    True while ``positions_complete`` is False), leaving latency-sensitive executor probes untouched.
    """
    info = verify_simulation_process(pid, expected_account=expected_account)
    live_caption = read_window_text(info.main_hwnd) or info.caption
    funds = parse_main_caption_funds(live_caption)

    acct_hwnd = account_hwnd if account_hwnd is not None else find_account_window(info.pid)
    if acct_hwnd is None and auto_recover_window:
        try:
            acct_hwnd = ensure_account_window(info.pid, open_if_missing=True, timeout=3.0)
        except WH6SafetyError:
            acct_hwnd = find_account_window(info.pid)

    minimized = bool(acct_hwnd and win32gui.IsIconic(acct_hwnd))
    if minimized and acct_hwnd and auto_recover_window:
        try:
            win32gui.ShowWindow(acct_hwnd, win32con.SW_RESTORE)
            minimized = bool(win32gui.IsIconic(acct_hwnd))
        except Exception:
            pass

    parsed: dict[str, Any] = {
        "current_contract": None,
        "positions": None,
        "orders": None,
        "trades": None,
        "positions_complete": False,
        "orders_complete": False,
        "trades_complete": False,
        "orders_hwnd": None,
        "positions_lvm_count": None,
    }

    if acct_hwnd and not minimized:
        uia, client = _get_uia()
        for attempt in range(2):
            try:
                cache = _build_cache_request(uia, client)
                root_el = client.ElementFromHandleBuildCache(acct_hwnd, cache)
                if root_el.CachedProcessId == info.pid:
                    parsed = _walk_account_tree(uia, root_el, info.pid)
                break
            except (comtypes.COMError, OSError):
                if attempt == 0 and auto_recover_window:
                    acct_hwnd = find_account_window(info.pid)
                    if not acct_hwnd:
                        break
                    continue
                break

        if acct_hwnd and not bool(win32gui.IsIconic(acct_hwnd)):
            if include_trades and parsed.get("positions_complete") and not parsed.get("trades_complete"):
                try:
                    ok_trd, trd_parsed = _switch_upper_tab_bg(uia, client, acct_hwnd, info.pid, "TRADES")
                    if ok_trd and trd_parsed is not None:
                        parsed["trades"] = trd_parsed["trades"]
                        parsed["trades_complete"] = True
                finally:
                    # Always restore the account window back to 2410 (持仓) for subsequent fast reads.
                    restored, _ = _switch_upper_tab_bg(uia, client, acct_hwnd, info.pid, "POSITIONS")
                    if not restored:
                        _switch_upper_tab_bg(uia, client, acct_hwnd, info.pid, "POSITIONS")
            elif (
                (include_trades or auto_restore_positions_tab)
                and parsed.get("trades_complete")
                and not parsed.get("positions_complete")
            ):
                ok_pos, pos_parsed = _switch_upper_tab_bg(uia, client, acct_hwnd, info.pid, "POSITIONS")
                if ok_pos and pos_parsed is not None:
                    parsed["positions"] = pos_parsed["positions"]
                    parsed["positions_complete"] = True
                    parsed["positions_lvm_count"] = pos_parsed.get("positions_lvm_count")
                    if pos_parsed.get("orders_complete") and not parsed.get("orders_complete"):
                        parsed["orders"] = pos_parsed["orders"]
                        parsed["orders_complete"] = True
                        parsed["orders_hwnd"] = pos_parsed.get("orders_hwnd")
                    if pos_parsed.get("current_contract") and not parsed.get("current_contract"):
                        parsed["current_contract"] = pos_parsed["current_contract"]

    return AccountSnapshot(
        captured_at=datetime.now(_BEIJING).isoformat(timespec="milliseconds"),
        process=info,
        funds=funds,
        account_hwnd=acct_hwnd,
        account_window_minimized=minimized,
        current_contract=parsed["current_contract"],
        positions=parsed["positions"],
        orders=parsed["orders"],
        trades=parsed["trades"],
        positions_complete=bool(parsed.get("positions_complete", False)),
        orders_complete=bool(parsed.get("orders_complete", False)),
        trades_complete=bool(parsed.get("trades_complete", False)),
        orders_hwnd=parsed.get("orders_hwnd"),
        positions_lvm_count=parsed.get("positions_lvm_count"),
    )
