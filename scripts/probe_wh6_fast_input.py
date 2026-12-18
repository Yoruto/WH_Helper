"""Safe non-order probe testing ValuePattern vs Clipboard Paste on WH6 controls 1974/1001/1976."""

from __future__ import annotations

import ctypes
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import comtypes.client
import win32api
import win32clipboard
import win32con
import win32gui

from bridges.wh6.executor import _find_child_by_aid, _focus_child_by_click, _read_control_text, ensure_english_ime
from bridges.wh6.guard import WH6SafetyError, verify_simulation_process
from bridges.wh6.launcher import launch_and_login_wh6
from bridges.wh6.reader import read_account_snapshot
from bridges.wh6.ui_tree import PopupGuard, collect_dialogs, collect_visible_windows, dismiss_dialog, load_ui_map
from bridges.wh6.window import ensure_account_window, restore_and_focus


def _get_uia():
    uia = comtypes.client.GetModule("UIAutomationCore.dll")
    client = comtypes.client.CreateObject(uia.CUIAutomation, interface=uia.IUIAutomation)
    return uia, client


def _press_enter() -> None:
    time.sleep(0.05)
    win32api.keybd_event(win32con.VK_RETURN, 0, 0, 0)
    win32api.keybd_event(win32con.VK_RETURN, 0, win32con.KEYEVENTF_KEYUP, 0)


def _try_uia_set_value(hwnd: int, text: str, *, press_enter: bool = False) -> tuple[bool, str]:
    try:
        uia, client = _get_uia()
        el = client.ElementFromHandle(hwnd)
        pat = el.GetCurrentPattern(uia.UIA_ValuePatternId)
        if not pat:
            return False, "NO_VALUE_PATTERN"
        val_pat = pat.QueryInterface(uia.IUIAutomationValuePattern)
        _focus_child_by_click(hwnd)
        val_pat.SetValue(text)
        if press_enter:
            _press_enter()
        return True, "OK"
    except Exception as exc:
        return False, repr(exc)


def _try_clipboard_paste(hwnd: int, text: str, *, press_enter: bool = False) -> tuple[bool, str]:
    backup = None
    win32clipboard.OpenClipboard()
    try:
        if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
            backup = win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text)
    finally:
        win32clipboard.CloseClipboard()

    try:
        _focus_child_by_click(hwnd)
        ensure_english_ime(hwnd)
        win32api.keybd_event(win32con.VK_CONTROL, 0, 0, 0)
        win32api.keybd_event(ord("A"), 0, 0, 0)
        time.sleep(0.02)
        win32api.keybd_event(ord("A"), 0, win32con.KEYEVENTF_KEYUP, 0)
        win32api.keybd_event(ord("V"), 0, 0, 0)
        time.sleep(0.02)
        win32api.keybd_event(ord("V"), 0, win32con.KEYEVENTF_KEYUP, 0)
        win32api.keybd_event(win32con.VK_CONTROL, 0, win32con.KEYEVENTF_KEYUP, 0)
        if press_enter:
            _press_enter()
        return True, "OK"
    finally:
        win32clipboard.OpenClipboard()
        try:
            win32clipboard.EmptyClipboard()
            if backup is not None:
                win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, backup)
        finally:
            win32clipboard.CloseClipboard()


def main() -> int:
    try:
        proc = verify_simulation_process()
    except WH6SafetyError:
        from contracts import resolve_app_path

        proc = launch_and_login_wh6(
            exe_path=None,
            credentials_file=resolve_app_path(".local/wh6_credentials.json"),
        )
        time.sleep(1.0)

    ui_map = load_ui_map()
    guard = PopupGuard(ui_map, dismiss_fn=dismiss_dialog)
    dlgs = collect_dialogs(proc.pid, ui_map)
    if dlgs:
        decs = guard.sweep(dlgs)
        print("Swept startup dialogs:", [(d.title, dec.category.value, dec.action) for d, dec in zip(dlgs, decs)])

    try:
        acct_hwnd = ensure_account_window(proc.pid, open_if_missing=True, timeout=5.0)
    except WH6SafetyError:
        print("Visible windows:", [(w.hwnd, w.class_name, w.title) for w in collect_visible_windows(proc.pid)])
        raise
    restore_and_focus(acct_hwnd)
    ensure_english_ime(acct_hwnd)

    h_1974 = _find_child_by_aid(acct_hwnd, 1974)
    h_1001 = _find_child_by_aid(acct_hwnd, 1001)
    h_1976 = _find_child_by_aid(acct_hwnd, 1976)
    print(f"Handles: 1974={h_1974}, 1001={h_1001}, 1976={h_1976}")

    initial = read_account_snapshot(proc.pid, account_hwnd=acct_hwnd)
    print(f"Initial contract={initial.current_contract}, lots={_read_control_text(h_1976) if h_1976 else None}")

    for label, hwnd, target in [
        ("1001_UIA_VALUE", h_1001, "y2701"),
        ("1974_UIA_VALUE", h_1974, "ru2701"),
        ("1001_CLIPBOARD", h_1001, "MA705"),
    ]:
        if not hwnd:
            print(f"{label}: MISSING_HWND")
            continue
        t0 = time.perf_counter()
        ok, msg = (
            _try_uia_set_value(hwnd, target, press_enter=True)
            if "UIA" in label
            else _try_clipboard_paste(hwnd, target, press_enter=True)
        )
        time.sleep(0.4)
        edit_rb = _read_control_text(h_1001) if h_1001 else None
        snap = read_account_snapshot(proc.pid, account_hwnd=acct_hwnd)
        dt_ms = (time.perf_counter() - t0) * 1000.0
        print(
            f"{label}: target={target} ok={ok} ({msg}) elapsed={dt_ms:.1f}ms "
            f"edit_1001={edit_rb!r} panel_contract={snap.current_contract!r}"
        )

    for label, hwnd, target in [
        ("1976_UIA_VALUE", h_1976, "3"),
        ("1976_CLIPBOARD", h_1976, "2"),
    ]:
        if not hwnd:
            print(f"{label}: MISSING_HWND")
            continue
        t0 = time.perf_counter()
        ok, msg = (
            _try_uia_set_value(hwnd, target, press_enter=False)
            if "UIA" in label
            else _try_clipboard_paste(hwnd, target, press_enter=False)
        )
        time.sleep(0.2)
        rb = _read_control_text(hwnd)
        dt_ms = (time.perf_counter() - t0) * 1000.0
        print(f"{label}: target={target} ok={ok} ({msg}) elapsed={dt_ms:.1f}ms readback={rb!r}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
