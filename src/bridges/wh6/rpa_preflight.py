"""RPA pre-flight responsiveness checks, bounded Win32 messaging, and STA UIA helpers for WH6."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import threading
from typing import Any

import comtypes
import comtypes.client
import win32con
import win32gui

_SMTO_BLOCK = 0x0001
_SMTO_ABORTIFHUNG = 0x0002
_WM_NULL = 0x0000
_PWD_EDIT_ID = 1967
_LOGIN_BTN_ID = 1970

_UIA_TLS = threading.local()


def send_message_timeout(
    hwnd: int,
    msg: int,
    wparam: int = 0,
    lparam: int = 0,
    *,
    timeout_ms: int = 2000,
) -> tuple[bool, int]:
    """Send a Win32 message with SMTO_ABORTIFHUNG | SMTO_BLOCK so hung target windows never deadlock."""
    result = ctypes.c_size_t(0)
    ok = ctypes.windll.user32.SendMessageTimeoutW(
        wintypes.HWND(int(hwnd)),
        wintypes.UINT(int(msg)),
        wintypes.WPARAM(int(wparam)),
        wintypes.LPARAM(int(lparam)),
        wintypes.UINT(_SMTO_ABORTIFHUNG | _SMTO_BLOCK),
        wintypes.UINT(max(100, int(timeout_ms))),
        ctypes.byref(result),
    )
    return bool(ok), int(result.value)


def is_window_responsive(hwnd: int | None, *, timeout_ms: int = 1000) -> bool:
    """Return True when `hwnd` is a valid window whose message loop responds to WM_NULL within timeout."""
    if not hwnd:
        return False
    try:
        if not win32gui.IsWindow(int(hwnd)):
            return False
    except win32gui.error:
        return False
    ok, _ = send_message_timeout(int(hwnd), _WM_NULL, 0, 0, timeout_ms=timeout_ms)
    return ok


def is_trading_login_dialog_hwnd(hwnd: int) -> bool:
    """Return True if `#32770` `hwnd` is the WH6 trading account login dialog (Edit 1967 + Button 1970)."""
    has_pwd = False
    has_login = False

    def _ccb(ch: int, _: Any) -> bool:
        nonlocal has_pwd, has_login
        try:
            if not win32gui.IsWindowVisible(ch):
                return True
            cid = win32gui.GetDlgCtrlID(ch)
            cls = win32gui.GetClassName(ch)
            if cls == "Edit" and cid == _PWD_EDIT_ID:
                has_pwd = True
            elif cls == "Button" and cid == _LOGIN_BTN_ID:
                has_login = True
            if has_pwd and has_login:
                return False
        except win32gui.error:
            pass
        return True

    try:
        win32gui.EnumChildWindows(int(hwnd), _ccb, None)
    except win32gui.error:
        pass
    return has_pwd and has_login


def get_bounded_uia(
    *,
    transaction_timeout_ms: int = 2500,
    connection_timeout_ms: int = 2500,
) -> tuple[Any, Any]:
    """Return thread-local `(uia_mod, client)` with COM initialized and bounded UIA timeouts."""
    uia = getattr(_UIA_TLS, "uia", None)
    client = getattr(_UIA_TLS, "client", None)
    if uia is None or client is None:
        if not getattr(_UIA_TLS, "com_initialized", False):
            try:
                comtypes.CoInitializeEx(comtypes.COINIT_APARTMENTTHREADED)
            except OSError:
                # Thread may already be initialized in another COM apartment (e.g. MTA); reuse cleanly.
                pass
            _UIA_TLS.com_initialized = True
        uia = comtypes.client.GetModule("UIAutomationCore.dll")
        client = comtypes.client.CreateObject(uia.CUIAutomation, interface=uia.IUIAutomation)
        try:
            uia2_iface = getattr(uia, "IUIAutomation2", None)
            if uia2_iface is not None:
                c2 = client.QueryInterface(uia2_iface)
                c2.TransactionTimeout = max(500, int(transaction_timeout_ms))
                c2.ConnectionTimeout = max(500, int(connection_timeout_ms))
        except Exception:
            pass
        _UIA_TLS.uia = uia
        _UIA_TLS.client = client
    return uia, client


def safe_show_window_restore(hwnd: int) -> None:
    """Restore a minimized window without risking an unbounded synchronous ShowWindow block."""
    try:
        if win32gui.IsIconic(hwnd):
            if hasattr(win32gui, "ShowWindowAsync"):
                win32gui.ShowWindowAsync(hwnd, win32con.SW_RESTORE)
            else:
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
    except win32gui.error:
        pass
