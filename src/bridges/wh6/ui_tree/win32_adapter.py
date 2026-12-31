"""Win32/UIA window & dialog collector and action adapters for WH6 UI Space Tree."""

from __future__ import annotations

import ctypes
import time
from typing import Any

import comtypes.client
import win32api
import win32con
import win32gui
import win32process

from bridges.wh6.guard import read_window_text
from bridges.wh6.rpa_preflight import get_bounded_uia, is_trading_login_dialog_hwnd, send_message_timeout
from bridges.wh6.ui_tree.classifier import ScreenClassifier, VisibleWindowSnapshot
from bridges.wh6.ui_tree.popup_guard import DialogObservation
from bridges.wh6.ui_tree.schema import TransitionAction, UITransition, WH6UIMap
from bridges.wh6.window import restore_and_focus

_KNOWN_SCREEN_NODE_IDS = (
    "MAIN_WINDOW",
    "ACCOUNT_WINDOW",
    "ORDER_SMALL_WINDOW",
    "ORDER_LARGE_WINDOW",
    "REVIEW_WINDOW",
)
_PRICE_MODE_POPUP_BUTTONS = frozenset({"排队价", "对手价", "停板价", "最新价", "超价"})
_EMBEDDED_ORDER_PANEL_CORE_BUTTONS = frozenset({"买入", "卖出", "平仓", "撤单"})
_EMBEDDED_ORDER_PANEL_EXTRA_BUTTONS = frozenset({"反手", "添加条件单", "对价跟", "排队跟", "连续追", "FAK", "FOK"})
_CLASSIC_ORDER_PANEL_CORE_BUTTONS = frozenset({"平33%", "平50%", "平100%", "反手", "撤单"})
_CLASSIC_ORDER_PANEL_EXTRA_BUTTONS = frozenset(
    {
        "价格条件单",
        "时间条件单",
        "开盘触发条件单",
        "先开先平",
        "自动开平",
        "对价跟",
        "排队跟",
        "连续追",
        "行权弃权",
        "保值",
        "复位",
    }
)
_ORDER_PANEL_FORBIDDEN_MODAL_BUTTONS = frozenset(
    {"确定", "取消", "OK", "Cancel", "我知道了", "知道了", "同意", "是", "否"}
)


def is_embedded_order_panel_popup(title: str, buttons: dict[str, int] | set[str] | frozenset[str]) -> bool:
    """Return True for WH6's untitled `#32770` floating/embedded order panels.

    Supports both live-observed untitled (`title == ""`) layouts:
    1) Three-key panel: `买入/卖出/平仓/反手/添加条件单/撤单/对价跟/排队跟/连续追/FAK/FOK`.
    2) Classic full panel (WH6 6.8.977): `平33%/平50%/平100%/反手/撤单/下单（买 开仓）/价格条件单/...`.
    Dialogs with any title or standard modal confirm/dismiss buttons are never skipped.
    """
    if str(title or "").strip():
        return False
    labels = {str(lbl).strip() for lbl in buttons}
    if not labels:
        return False
    if labels & _ORDER_PANEL_FORBIDDEN_MODAL_BUTTONS:
        return False
    three_key_match = (
        len(labels & _EMBEDDED_ORDER_PANEL_CORE_BUTTONS) >= 3 and len(labels & _EMBEDDED_ORDER_PANEL_EXTRA_BUTTONS) >= 2
    )
    classic_match = (
        len(labels & _CLASSIC_ORDER_PANEL_CORE_BUTTONS) >= 3 and len(labels & _CLASSIC_ORDER_PANEL_EXTRA_BUTTONS) >= 3
    )
    return three_key_match or classic_match


def _is_known_screen_window(win: VisibleWindowSnapshot, ui_map: WH6UIMap) -> bool:
    for node_id in _KNOWN_SCREEN_NODE_IDS:
        node = ui_map.nodes.get(node_id)
        if node is None:
            continue
        if ScreenClassifier._matches_window(win, node.title_contains, node.class_name):
            return True
    return False


def collect_visible_windows(pid: int) -> list[VisibleWindowSnapshot]:
    """Enumerate visible top-level WH6 windows belonging to `pid` with visible control IDs."""
    fg = win32gui.GetForegroundWindow()
    snapshots: list[VisibleWindowSnapshot] = []

    def _cb(hwnd: int, _: Any) -> bool:
        try:
            if win32process.GetWindowThreadProcessId(hwnd)[1] != pid:
                return True
            if not win32gui.IsWindowVisible(hwnd):
                return True
            cls = win32gui.GetClassName(hwnd)
            title = read_window_text(hwnd).strip()
            enabled = bool(win32gui.IsWindowEnabled(hwnd))
        except win32gui.error:
            return True
        ctrl_ids: set[str] = set()
        if cls == "#32770":

            def _child_cb(ch: int, __: Any) -> bool:
                try:
                    if win32gui.IsWindowVisible(ch):
                        cid = win32gui.GetDlgCtrlID(ch)
                        if cid > 0:
                            ctrl_ids.add(str(cid))
                except win32gui.error:
                    pass
                return True

            try:
                win32gui.EnumChildWindows(hwnd, _child_cb, None)
            except win32gui.error:
                pass

        snapshots.append(
            VisibleWindowSnapshot(
                hwnd=hwnd,
                title=title,
                class_name=cls,
                is_foreground=(hwnd == fg),
                is_enabled=enabled,
                visible_control_ids=frozenset(ctrl_ids),
            )
        )
        return True

    try:
        win32gui.EnumWindows(_cb, None)
    except win32gui.error:
        pass
    return snapshots


def _read_dialog_contents(hwnd: int) -> tuple[tuple[str, ...], dict[str, int]]:
    texts: list[str] = []
    buttons: dict[str, int] = {}

    def _cb(ch: int, _: Any) -> bool:
        try:
            cls = win32gui.GetClassName(ch)
            txt = read_window_text(ch).strip()
        except win32gui.error:
            return True
        if txt:
            texts.append(txt)
        if cls == "Button" and txt:
            buttons[txt] = ch
        return True

    try:
        win32gui.EnumChildWindows(hwnd, _cb, None)
    except win32gui.error:
        pass
    return tuple(texts), buttons


def _is_dialog_modal_blocking(
    win: VisibleWindowSnapshot,
    all_windows: list[VisibleWindowSnapshot],
    ui_map: WH6UIMap,
) -> bool:
    """Return True only when Win32 shows a real modal block on main/account/owner windows."""
    # A disabled window is itself blocked underneath another modal dialog, not the active blocker.
    if not win.is_enabled:
        return False
    for node_id in ("MAIN_WINDOW", "ACCOUNT_WINDOW"):
        node = ui_map.nodes.get(node_id)
        if node is None:
            continue
        for other in all_windows:
            if other.hwnd == win.hwnd:
                continue
            if ScreenClassifier._matches_window(other, node.title_contains, node.class_name) and not other.is_enabled:
                return True
    try:
        owner = win32gui.GetWindow(win.hwnd, win32con.GW_OWNER)
        if owner and win32gui.IsWindow(owner) and not win32gui.IsWindowEnabled(owner):
            return True
    except win32gui.error:
        pass
    return False


def collect_dialogs(
    pid: int,
    ui_map: WH6UIMap,
    *,
    exclude_hwnds: set[int] | None = None,
    include_empty_title: bool = True,
    include_login_dialog: bool = False,
) -> list[DialogObservation]:
    """Collect visible popup `#32770` dialogs belonging to `pid`, excluding main/account screens."""
    excluded = set(exclude_hwnds or ())
    dialogs: list[DialogObservation] = []
    all_windows = collect_visible_windows(pid)
    for win in all_windows:
        if win.hwnd in excluded:
            continue
        if win.class_name != "#32770":
            continue
        if _is_known_screen_window(win, ui_map):
            continue
        if not include_login_dialog and is_trading_login_dialog_hwnd(win.hwnd):
            continue
        if not include_empty_title and not win.title:
            continue
        body_texts, buttons = _read_dialog_contents(win.hwnd)
        # Skip transient price-mode dropdown or empty keyboard wizard popups
        if not win.title and (not body_texts and not buttons):
            continue
        if not win.title and buttons and set(buttons).issubset(_PRICE_MODE_POPUP_BUTTONS):
            continue
        # Skip WH6's untitled floating/embedded order panel so PopupGuard never treats it as UNKNOWN modal.
        if is_embedded_order_panel_popup(win.title, buttons):
            continue
        dialogs.append(
            DialogObservation(
                hwnd=win.hwnd,
                title=win.title,
                class_name=win.class_name,
                body_texts=body_texts,
                buttons=buttons,
                is_modal_blocking=_is_dialog_modal_blocking(win, all_windows, ui_map),
            )
        )
    return dialogs


_CONSENT_CHECKBOX_LABELS = ("我已知晓并同意，不再提示", "我已知晓并同意,不再提示", "我已知晓并同意")


def _check_consent_checkbox_if_needed(obs: DialogObservation, btn_hwnd: int) -> None:
    """Tick WH6 disclaimer consent checkbox when the target button (e.g. '确定') is initially disabled."""
    if win32gui.IsWindowEnabled(btn_hwnd):
        return
    checkbox_hwnd: int | None = None
    for label in _CONSENT_CHECKBOX_LABELS:
        cand = obs.buttons.get(label)
        if cand is not None and win32gui.IsWindow(cand):
            checkbox_hwnd = cand
            break
    if checkbox_hwnd is None:
        for lbl, cand in obs.buttons.items():
            if "我已知晓并同意" in lbl and win32gui.IsWindow(cand):
                checkbox_hwnd = cand
                break
    if checkbox_hwnd is None:
        return
    try:
        ok_chk, checked = send_message_timeout(checkbox_hwnd, win32con.BM_GETCHECK, 0, 0, timeout_ms=2000)
        if ok_chk and checked != win32con.BST_CHECKED:
            win32gui.PostMessage(checkbox_hwnd, win32con.BM_CLICK, 0, 0)
            wait_until = time.monotonic() + 0.4
            while time.monotonic() < wait_until:
                if win32gui.IsWindowEnabled(btn_hwnd):
                    break
                time.sleep(0.03)
    except win32gui.error:
        pass


def dismiss_dialog(obs: DialogObservation, button_name: str | None) -> bool:
    """Safely dismiss a popup dialog by clicking its matched button or sending Esc/WM_CLOSE."""
    if not win32gui.IsWindow(obs.hwnd) or not win32gui.IsWindowVisible(obs.hwnd):
        return True
    btn_hwnd = obs.buttons.get(button_name) if button_name else None
    if btn_hwnd is not None and win32gui.IsWindow(btn_hwnd):
        if "免责声明" in obs.title:
            _check_consent_checkbox_if_needed(obs, btn_hwnd)
        if win32gui.IsWindowEnabled(btn_hwnd):
            win32gui.PostMessage(btn_hwnd, win32con.BM_CLICK, 0, 0)
        else:
            return False
    else:
        win32gui.PostMessage(obs.hwnd, win32con.WM_CLOSE, 0, 0)

    deadline = time.monotonic() + 0.8
    while time.monotonic() < deadline:
        if not win32gui.IsWindow(obs.hwnd) or not win32gui.IsWindowVisible(obs.hwnd):
            return True
        time.sleep(0.05)

    try:
        restore_and_focus(obs.hwnd)
        win32api.keybd_event(win32con.VK_ESCAPE, 0, 0, 0)
        win32api.keybd_event(win32con.VK_ESCAPE, 0, win32con.KEYEVENTF_KEYUP, 0)
        time.sleep(0.1)
    except win32gui.error:
        pass
    return not win32gui.IsWindow(obs.hwnd) or not win32gui.IsWindowVisible(obs.hwnd)


def _send_hotkey(action: str) -> None:
    tokens = [tok.strip().upper() for tok in action.split("+") if tok.strip()]
    vks: list[int] = []
    for tok in tokens:
        if tok == "CTRL":
            vks.append(win32con.VK_CONTROL)
        elif tok == "ALT":
            vks.append(win32con.VK_MENU)
        elif tok == "SPACE":
            vks.append(win32con.VK_SPACE)
        elif tok in {"~", "`"}:
            vks.append(0xC0)
        elif len(tok) == 1:
            vks.append(ord(tok))
    for vk in vks:
        scan = win32api.MapVirtualKey(vk, 0)
        win32api.keybd_event(vk, scan, 0, 0)
    time.sleep(0.05)
    for vk in reversed(vks):
        scan = win32api.MapVirtualKey(vk, 0)
        win32api.keybd_event(vk, scan, win32con.KEYEVENTF_KEYUP, 0)


def _click_tab_by_name(acct_hwnd: int, tab_name: str) -> bool:
    uia, client = get_bounded_uia()
    root = client.ElementFromHandle(acct_hwnd)
    cond = client.CreatePropertyCondition(uia.UIA_ControlTypePropertyId, uia.UIA_TabItemControlTypeId)
    tabs = root.FindAll(uia.TreeScope_Descendants, cond)
    if not tabs:
        return False
    for i in range(tabs.Length):
        item = tabs.GetElement(i)
        name = (item.CurrentName or "").strip()
        if name == tab_name or tab_name in name:
            try:
                sel = item.GetCurrentPattern(uia.UIA_SelectionItemPatternId)
                if sel is not None:
                    sel.QueryInterface(uia.IUIAutomationSelectionItemPattern).Select()
                    time.sleep(0.15)
                    return True
            except comtypes.COMError:
                pass
            try:
                if bool(item.CurrentIsOffscreen):
                    return False
                rect = item.CurrentBoundingRectangle
                a_left, a_top, a_right, a_bottom = win32gui.GetWindowRect(acct_hwnd)
                acct_pid = win32process.GetWindowThreadProcessId(acct_hwnd)[1]
            except Exception:
                return False
            ix1 = max(int(rect.left), int(a_left))
            iy1 = max(int(rect.top), int(a_top))
            ix2 = min(int(rect.right), int(a_right))
            iy2 = min(int(rect.bottom), int(a_bottom))
            if ix2 <= ix1 or iy2 <= iy1 or not acct_pid:
                return False
            cx = (ix1 + ix2) // 2
            cy = (iy1 + iy2) // 2
            try:
                hit = win32gui.WindowFromPoint((cx, cy))
                if not hit:
                    return False
                if win32process.GetWindowThreadProcessId(hit)[1] != acct_pid:
                    return False
                if hit != acct_hwnd and not win32gui.IsChild(acct_hwnd, hit):
                    return False
            except Exception:
                return False
            win32api.SetCursorPos((cx, cy))
            win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, cx, cy, 0, 0)
            win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, cx, cy, 0, 0)
            time.sleep(0.15)
            return True
    return False


_WM_USER = 0x0400
_TB_GETBUTTON = _WM_USER + 23
_TB_BUTTONCOUNT = _WM_USER + 24
_TB_GETITEMRECT = _WM_USER + 29
_TB_GETBUTTONTEXTW = _WM_USER + 75
_MN_GETHMENU = 0x01E1
_PROCESS_VM_OPS = 0x0008 | 0x0010 | 0x0020
_MEM_COMMIT_RESERVE = 0x1000 | 0x2000
_MEM_RELEASE = 0x8000
_PAGE_READWRITE = 0x04
_MF_GRAYED_OR_DISABLED = 0x0001 | 0x0002


def _make_tbbutton_struct() -> type[ctypes.Structure]:
    if ctypes.sizeof(ctypes.c_void_p) == 8:

        class _TBBUTTON64(ctypes.Structure):
            _fields_ = [
                ("iBitmap", ctypes.c_int),
                ("idCommand", ctypes.c_int),
                ("fsState", ctypes.c_ubyte),
                ("fsStyle", ctypes.c_ubyte),
                ("bReserved", ctypes.c_ubyte * 6),
                ("dwData", ctypes.c_uint64),
                ("iString", ctypes.c_int64),
            ]

        return _TBBUTTON64

    class _TBBUTTON32(ctypes.Structure):
        _fields_ = [
            ("iBitmap", ctypes.c_int),
            ("idCommand", ctypes.c_int),
            ("fsState", ctypes.c_ubyte),
            ("fsStyle", ctypes.c_ubyte),
            ("bReserved", ctypes.c_ubyte * 2),
            ("dwData", ctypes.c_uint32),
            ("iString", ctypes.c_int32),
        ]

    return _TBBUTTON32


class _WIN32_RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


def find_toolbar_button_rect(main_hwnd: int, label: str) -> tuple[int, tuple[int, int, int, int]] | None:
    """Locate a visible Win32 ToolbarWindow32 button matching ``label`` and return (tb_hwnd, client_rect)."""
    tbs: list[int] = []

    def _ccb(ch: int, _: object) -> bool:
        try:
            if win32gui.GetClassName(ch) == "ToolbarWindow32" and win32gui.IsWindowVisible(ch):
                tbs.append(ch)
        except win32gui.error:
            pass
        return True

    try:
        win32gui.EnumChildWindows(main_hwnd, _ccb, None)
    except win32gui.error:
        return None
    if not tbs:
        return None

    try:
        target_pid = win32process.GetWindowThreadProcessId(main_hwnd)[1]
    except win32gui.error:
        return None
    if not target_pid:
        return None

    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.VirtualAllocEx.restype = ctypes.c_void_p
    kernel32.VirtualAllocEx.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_uint32,
        ctypes.c_uint32,
    ]
    kernel32.VirtualFreeEx.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32]
    kernel32.ReadProcessMemory.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]

    hproc = kernel32.OpenProcess(_PROCESS_VM_OPS, 0, target_pid)
    if not hproc:
        return None
    remote = kernel32.VirtualAllocEx(hproc, None, 1024, _MEM_COMMIT_RESERVE, _PAGE_READWRITE)
    if not remote:
        kernel32.CloseHandle(hproc)
        return None

    tbbutton_cls = _make_tbbutton_struct()
    try:
        remote_addr = int(remote)
        for tb in tbs:
            ok_cnt, cnt = send_message_timeout(tb, _TB_BUTTONCOUNT, 0, 0, timeout_ms=1000)
            if not ok_cnt or cnt <= 0 or cnt > 64:
                continue
            for idx in range(int(cnt)):
                ok_btn, _ = send_message_timeout(tb, _TB_GETBUTTON, idx, remote_addr, timeout_ms=1000)
                if not ok_btn:
                    continue
                tbb = tbbutton_cls()
                read_bytes = ctypes.c_size_t(0)
                if not kernel32.ReadProcessMemory(
                    hproc, ctypes.c_void_p(remote_addr), ctypes.byref(tbb), ctypes.sizeof(tbb), ctypes.byref(read_bytes)
                ):
                    continue
                ok_txt, tlen = send_message_timeout(
                    tb, _TB_GETBUTTONTEXTW, int(tbb.idCommand), remote_addr + 512, timeout_ms=1000
                )
                if not ok_txt or tlen <= 0 or tlen > 128:
                    continue
                buf = (ctypes.c_wchar * (int(tlen) + 1))()
                if not kernel32.ReadProcessMemory(
                    hproc,
                    ctypes.c_void_p(remote_addr + 512),
                    buf,
                    (int(tlen) + 1) * ctypes.sizeof(ctypes.c_wchar),
                    ctypes.byref(read_bytes),
                ):
                    continue
                if buf.value.strip() != label:
                    continue
                ok_rc, _ = send_message_timeout(tb, _TB_GETITEMRECT, idx, remote_addr + 256, timeout_ms=1000)
                if not ok_rc:
                    continue
                rc = _WIN32_RECT()
                if not kernel32.ReadProcessMemory(
                    hproc,
                    ctypes.c_void_p(remote_addr + 256),
                    ctypes.byref(rc),
                    ctypes.sizeof(rc),
                    ctypes.byref(read_bytes),
                ):
                    continue
                if rc.right > rc.left and rc.bottom > rc.top:
                    return tb, (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))
        return None
    finally:
        kernel32.VirtualFreeEx(hproc, remote, 0, _MEM_RELEASE)
        kernel32.CloseHandle(hproc)


def find_popup_menu_hwnd(pid: int) -> int | None:
    """Locate a visible Win32 popup menu (#32768) owned by ``pid``."""
    found: list[int] = []

    def _mcb(hwnd: int, _: object) -> bool:
        try:
            if (
                win32process.GetWindowThreadProcessId(hwnd)[1] == pid
                and win32gui.IsWindowVisible(hwnd)
                and win32gui.GetClassName(hwnd) == "#32768"
            ):
                found.append(hwnd)
        except win32gui.error:
            pass
        return True

    try:
        win32gui.EnumWindows(_mcb, None)
    except win32gui.error:
        return None
    return found[0] if found else None


def _walk_hmenu_command_id(hmenu: int, parts: tuple[str, ...]) -> int | None:
    """Walk an HMENU (and nested submenus) matching tab-stripped item labels exactly."""
    if not parts:
        return None
    user32 = ctypes.windll.user32
    cnt = int(user32.GetMenuItemCount(ctypes.c_void_p(int(hmenu))))
    if cnt <= 0:
        return None
    target = parts[0].strip()
    for idx in range(cnt):
        buf = ctypes.create_unicode_buffer(128)
        user32.GetMenuStringW(ctypes.c_void_p(int(hmenu)), idx, buf, 128, win32con.MF_BYPOSITION)
        base_label = buf.value.split("\t", 1)[0].strip()
        if base_label != target:
            continue
        state = int(user32.GetMenuState(ctypes.c_void_p(int(hmenu)), idx, win32con.MF_BYPOSITION))
        if state == -1 or (state & _MF_GRAYED_OR_DISABLED):
            return None
        if len(parts) == 1:
            cmd_id = int(user32.GetMenuItemID(ctypes.c_void_p(int(hmenu)), idx))
            return cmd_id if cmd_id > 0 else None
        sub = user32.GetSubMenu(ctypes.c_void_p(int(hmenu)), idx)
        if not sub:
            return None
        return _walk_hmenu_command_id(int(sub), parts[1:])
    return None


def read_menu_command_id(menu_hwnd: int, menu_path: str | tuple[str, ...]) -> int | None:
    """Read the command ID of an enabled menu item/submenu path via MN_GETHMENU."""
    parts = (
        tuple(p.strip() for p in menu_path.split(">") if p.strip())
        if isinstance(menu_path, str)
        else tuple(p.strip() for p in menu_path if p.strip())
    )
    if not parts:
        return None
    ok_hm, hmenu = send_message_timeout(menu_hwnd, _MN_GETHMENU, 0, 0, timeout_ms=1000)
    if not ok_hm or not hmenu:
        return None
    return _walk_hmenu_command_id(int(hmenu), parts)


def dismiss_popup_menu(main_hwnd: int, menu_hwnd: int | None) -> None:
    try:
        win32gui.PostMessage(main_hwnd, win32con.WM_CANCELMODE, 0, 0)
    except win32gui.error:
        pass
    if menu_hwnd is not None:
        try:
            if win32gui.IsWindow(menu_hwnd):
                win32gui.PostMessage(menu_hwnd, win32con.WM_KEYDOWN, win32con.VK_ESCAPE, 0)
                win32gui.PostMessage(menu_hwnd, win32con.WM_KEYUP, win32con.VK_ESCAPE, 0)
        except win32gui.error:
            pass


def invoke_menu_command(main_hwnd: int, menu_path: str, *, wait_timeout: float = 1.0) -> bool:
    """Invoke a WH6 top-bar menu command (e.g. '账户>期货账户>账户大窗口') dynamically via Win32."""
    parts = tuple(p.strip() for p in menu_path.split(">") if p.strip())
    if len(parts) < 2:
        return False
    top_label, sub_parts = parts[0], parts[1:]
    try:
        target_pid = win32process.GetWindowThreadProcessId(main_hwnd)[1]
        if not target_pid:
            return False
        hit = find_toolbar_button_rect(main_hwnd, top_label)
        if hit is None:
            return False
        tb_hwnd, rc = hit
        cx = (rc[0] + rc[2]) // 2
        cy = (rc[1] + rc[3]) // 2
        lparam = win32api.MAKELONG(cx, cy)
        win32gui.PostMessage(tb_hwnd, win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, lparam)
        time.sleep(0.04)
        win32gui.PostMessage(tb_hwnd, win32con.WM_LBUTTONUP, 0, lparam)

        menu_hwnd: int | None = None
        cmd_id: int | None = None
        try:
            deadline = time.monotonic() + max(0.2, float(wait_timeout))
            while time.monotonic() < deadline and menu_hwnd is None:
                menu_hwnd = find_popup_menu_hwnd(target_pid)
                if menu_hwnd is None:
                    time.sleep(0.05)
            if menu_hwnd is None:
                return False
            cmd_id = read_menu_command_id(menu_hwnd, sub_parts)
        finally:
            if menu_hwnd is not None:
                dismiss_popup_menu(main_hwnd, menu_hwnd)
                time.sleep(0.15)
        if cmd_id is None or cmd_id <= 0:
            return False
        win32gui.PostMessage(main_hwnd, win32con.WM_COMMAND, cmd_id, 0)
        return True
    except Exception:
        return False


def _execute_single_action(
    ui_map: WH6UIMap,
    windows: list[VisibleWindowSnapshot],
    source: str,
    act: TransitionAction,
    *,
    main_hwnd: int | None = None,
) -> bool:
    if act.action_type == "menu_command":
        target_hwnd = main_hwnd
        if target_hwnd is None:
            main_node = ui_map.nodes.get("MAIN_WINDOW")
            for w in windows:
                if main_node and ScreenClassifier._matches_window(w, main_node.title_contains, main_node.class_name):
                    target_hwnd = w.hwnd
                    break
        if target_hwnd is None:
            return False
        restore_and_focus(target_hwnd)
        time.sleep(0.15)
        if invoke_menu_command(target_hwnd, act.action):
            time.sleep(0.3)
            return True
        return False

    if act.action_type == "hotkey":
        target_hwnd = main_hwnd
        if target_hwnd is None:
            main_node = ui_map.nodes.get("MAIN_WINDOW")
            for w in windows:
                if main_node and ScreenClassifier._matches_window(w, main_node.title_contains, main_node.class_name):
                    target_hwnd = w.hwnd
                    break
        if target_hwnd is not None:
            restore_and_focus(target_hwnd)
            time.sleep(0.2)
        _send_hotkey(act.action)
        time.sleep(0.3)
        return True

    if act.action_type == "close_window":
        src_node = ui_map.nodes.get(source)
        for w in windows:
            if src_node and ScreenClassifier._matches_window(w, src_node.title_contains, src_node.class_name):
                win32gui.PostMessage(w.hwnd, win32con.WM_CLOSE, 0, 0)
                time.sleep(0.25)
                return True
        return True

    if act.action_type == "click_tab":
        acct_node = ui_map.nodes.get("ACCOUNT_WINDOW")
        for w in windows:
            if acct_node and ScreenClassifier._matches_window(w, acct_node.title_contains, acct_node.class_name):
                restore_and_focus(w.hwnd)
                return _click_tab_by_name(w.hwnd, act.action)
        return False

    return False


def execute_ui_transition(
    pid: int,
    ui_map: WH6UIMap,
    tr: UITransition,
    *,
    main_hwnd: int | None = None,
) -> None:
    """Execute one WH6 UI Space Tree transition, trying primary then fallback actions in order."""
    windows = collect_visible_windows(pid)
    for act in tr.actions:
        if _execute_single_action(ui_map, windows, tr.source, act, main_hwnd=main_hwnd):
            return
