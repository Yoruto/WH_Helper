"""Window discovery and safe activation helpers for WH6 simulation terminals."""

from __future__ import annotations

import ctypes
import time
from typing import Any

import win32api
import win32con
import win32gui
import win32process

from bridges.wh6.guard import WH6SafetyError, read_window_text, verify_simulation_process
from bridges.wh6.rpa_preflight import is_window_responsive, safe_show_window_restore


def find_account_window(pid: int) -> int | None:
    """Locate the WH6 '账户大窗口' (#32770) belonging to `pid`."""
    candidates: list[int] = []

    def _enum_cb(hwnd: int, _: Any) -> None:
        if win32process.GetWindowThreadProcessId(hwnd)[1] != pid:
            return
        if not win32gui.IsWindowVisible(hwnd):
            return
        if win32gui.GetClassName(hwnd) != "#32770":
            return
        text = read_window_text(hwnd)
        if "模拟" in text and "账户" in text:
            candidates.append(hwnd)

    win32gui.EnumWindows(_enum_cb, None)
    return candidates[0] if candidates else None


def find_order_small_windows(pid: int) -> list[int]:
    """Read-only lookup for visible '下单小窗口' (#32770) HWNDs belonging to `pid`."""
    targets: list[int] = []

    def _enum_cb(hwnd: int, _: Any) -> None:
        try:
            if win32process.GetWindowThreadProcessId(hwnd)[1] != pid:
                return
            if not win32gui.IsWindowVisible(hwnd):
                return
            if win32gui.GetClassName(hwnd) != "#32770":
                return
            text = read_window_text(hwnd).strip()
            if text == "下单小窗口" or "下单小窗口" in text:
                targets.append(hwnd)
        except win32gui.error:
            pass

    try:
        win32gui.EnumWindows(_enum_cb, None)
    except win32gui.error:
        return []
    return targets


def _is_hung_window(hwnd: int) -> bool:
    try:
        return bool(ctypes.windll.user32.IsHungAppWindow(int(hwnd)))
    except Exception:
        return False


def close_order_small_windows(pid: int, *, wait_timeout: float = 0.6) -> int:
    """Close any stray '下单小窗口' (#32770) belonging to `pid` via WM_CLOSE."""
    targets = find_order_small_windows(pid)
    if not targets:
        return 0

    closed = 0
    for hwnd in targets:
        if _is_hung_window(hwnd):
            continue
        try:
            win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
            closed += 1
        except win32gui.error:
            pass
    if closed and wait_timeout > 0:
        deadline = time.monotonic() + float(wait_timeout)
        while time.monotonic() < deadline:
            if all(not win32gui.IsWindow(h) or not win32gui.IsWindowVisible(h) for h in targets):
                break
            time.sleep(0.05)
    return closed


def restore_and_focus(hwnd: int) -> None:
    """Restore if minimized and bring the verified window to foreground safely (hang-resistant)."""
    safe_show_window_restore(hwnd)
    fg = win32gui.GetForegroundWindow()
    if fg == hwnd:
        return
    if not is_window_responsive(hwnd, timeout_ms=1000):
        return
    fg_responsive = bool(fg) and is_window_responsive(fg, timeout_ms=800)
    fg_tid = win32process.GetWindowThreadProcessId(fg)[0] if (fg and fg_responsive) else 0
    target_tid = win32process.GetWindowThreadProcessId(hwnd)[0]
    cur_tid = win32api.GetCurrentThreadId()
    attached_fg = False
    attached_target = False
    try:
        if fg_tid and fg_tid != cur_tid:
            win32process.AttachThreadInput(cur_tid, fg_tid, True)
            attached_fg = True
        if target_tid and target_tid != cur_tid and target_tid != fg_tid:
            win32process.AttachThreadInput(cur_tid, target_tid, True)
            attached_target = True
        win32gui.BringWindowToTop(hwnd)
        win32gui.SetForegroundWindow(hwnd)
        if win32gui.GetForegroundWindow() != hwnd:
            flags = win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_SHOWWINDOW
            win32gui.SetWindowPos(hwnd, win32con.HWND_TOPMOST, 0, 0, 0, 0, flags)
            win32gui.SetWindowPos(hwnd, win32con.HWND_NOTOPMOST, 0, 0, 0, 0, flags)
            win32gui.SetForegroundWindow(hwnd)
    except win32gui.error:
        pass
    finally:
        if attached_target:
            try:
                win32process.AttachThreadInput(cur_tid, target_tid, False)
            except win32gui.error:
                pass
        if attached_fg:
            try:
                win32process.AttachThreadInput(cur_tid, fg_tid, False)
            except win32gui.error:
                pass


def _send_ctrl_tilde() -> None:
    """Send Ctrl+~ hotkey to toggle/open the WH6 account window."""
    scan_ctrl = win32api.MapVirtualKey(win32con.VK_CONTROL, 0)
    scan_tilde = win32api.MapVirtualKey(0xC0, 0)
    win32api.keybd_event(win32con.VK_CONTROL, scan_ctrl, 0, 0)
    win32api.keybd_event(0xC0, scan_tilde, 0, 0)
    time.sleep(0.05)
    win32api.keybd_event(0xC0, scan_tilde, win32con.KEYEVENTF_KEYUP, 0)
    win32api.keybd_event(win32con.VK_CONTROL, scan_ctrl, win32con.KEYEVENTF_KEYUP, 0)


def _open_account_window_via_menu(main_hwnd: int) -> bool:
    """Open WH6's '账户大窗口' via top menu '账户>期货账户>账户大窗口' (IME/hotkey-free)."""
    from bridges.wh6.ui_tree import invoke_menu_command

    return invoke_menu_command(main_hwnd, "账户>期货账户>账户大窗口")


def ensure_account_window(pid: int | None = None, *, open_if_missing: bool = False, timeout: float = 3.0) -> int:
    """Return the account window HWND, opening it via menu first and falling back to Ctrl+~."""
    info = verify_simulation_process(pid)
    hwnd = find_account_window(info.pid)
    if hwnd is not None:
        return hwnd
    if not open_if_missing:
        raise WH6SafetyError(f"WH6 模拟进程 {info.pid} 未打开“账户大窗口”")

    deadline = time.monotonic() + max(0.5, float(timeout))
    close_order_small_windows(info.pid, wait_timeout=0.5)
    restore_and_focus(info.main_hwnd)
    # Wait briefly for WH6 to finish auto-opening/restoring its owned account dialog
    # (e.g. immediately after login or un-minimize) so we do not send a toggle action
    # that would close an account window that is already appearing.
    settle_deadline = min(deadline, time.monotonic() + min(0.8, max(0.25, float(timeout) * 0.25)))
    while time.monotonic() < settle_deadline:
        hwnd = find_account_window(info.pid)
        if hwnd is not None:
            return hwnd
        time.sleep(0.1)

    max_attempts = 3
    retry_wait = min(1.5, max(0.6, float(timeout) * 0.4))
    for attempt in range(max_attempts):
        if time.monotonic() >= deadline:
            break
        if attempt > 0:
            close_order_small_windows(info.pid, wait_timeout=0.3)
            restore_and_focus(info.main_hwnd)
            time.sleep(0.15)
            # Clear any sub-control focus trap before retrying
            scan_esc = win32api.MapVirtualKey(win32con.VK_ESCAPE, 0)
            win32api.keybd_event(win32con.VK_ESCAPE, scan_esc, 0, 0)
            time.sleep(0.04)
            win32api.keybd_event(win32con.VK_ESCAPE, scan_esc, win32con.KEYEVENTF_KEYUP, 0)
            time.sleep(0.1)
            hwnd = find_account_window(info.pid)
            if hwnd is not None:
                return hwnd
        # Prefer explicit menu path on attempt 0; fall back to Ctrl+~ if menu fails or didn't open the dialog.
        if not (attempt == 0 and _open_account_window_via_menu(info.main_hwnd)):
            _send_ctrl_tilde()
        attempt_deadline = min(deadline, time.monotonic() + retry_wait)
        while time.monotonic() < attempt_deadline:
            hwnd = find_account_window(info.pid)
            if hwnd is not None:
                # Confirm the window stays visible briefly (guards against delayed toggle races)
                time.sleep(0.15)
                stable_hwnd = find_account_window(info.pid)
                if stable_hwnd is not None:
                    return stable_hwnd
            time.sleep(0.1)

    hwnd = find_account_window(info.pid)
    if hwnd is not None:
        return hwnd
    raise WH6SafetyError(f"打开“账户大窗口”（菜单及 Ctrl+~）后在 {timeout}s 内未检测到窗口")
