"""Win32/UIA window & dialog collector and action adapters for WH6 UI Space Tree."""

from __future__ import annotations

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
from bridges.wh6.ui_tree.schema import UITransition, WH6UIMap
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


def is_embedded_order_panel_popup(title: str, buttons: dict[str, int] | set[str] | frozenset[str]) -> bool:
    """Return True for WH6's untitled `#32770` floating/embedded three-key order panel.

    Observed in live WH6 sessions (`title == ""`) with buttons such as
    `买入/卖出/平仓/反手/添加条件单/撤单/对价跟/排队跟/连续追/FAK/FOK`.
    It is a persistent trading panel rather than a blocking alert or confirmation dialog.
    """
    if str(title or "").strip():
        return False
    labels = {str(lbl).strip() for lbl in buttons}
    if not labels:
        return False
    core_hits = len(labels & _EMBEDDED_ORDER_PANEL_CORE_BUTTONS)
    extra_hits = len(labels & _EMBEDDED_ORDER_PANEL_EXTRA_BUTTONS)
    return core_hits >= 3 and extra_hits >= 2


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
    for win in collect_visible_windows(pid):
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
                is_modal_blocking=True,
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
            rect = item.CurrentBoundingRectangle
            cx = (rect.left + rect.right) // 2
            cy = (rect.top + rect.bottom) // 2
            win32api.SetCursorPos((cx, cy))
            win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, cx, cy, 0, 0)
            win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, cx, cy, 0, 0)
            time.sleep(0.15)
            return True
    return False


def execute_ui_transition(
    pid: int,
    ui_map: WH6UIMap,
    tr: UITransition,
    *,
    main_hwnd: int | None = None,
) -> None:
    """Execute one WH6 UI Space Tree transition via Win32/UIA."""
    windows = collect_visible_windows(pid)
    if tr.action_type == "hotkey":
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
        _send_hotkey(tr.action)
        time.sleep(0.3)
        return

    if tr.action_type == "close_window":
        src_node = ui_map.nodes.get(tr.source)
        for w in windows:
            if src_node and ScreenClassifier._matches_window(w, src_node.title_contains, src_node.class_name):
                win32gui.PostMessage(w.hwnd, win32con.WM_CLOSE, 0, 0)
                time.sleep(0.25)
                return
        return

    if tr.action_type == "click_tab":
        acct_node = ui_map.nodes.get("ACCOUNT_WINDOW")
        for w in windows:
            if acct_node and ScreenClassifier._matches_window(w, acct_node.title_contains, acct_node.class_name):
                restore_and_focus(w.hwnd)
                _click_tab_by_name(w.hwnd, tr.action)
                return
