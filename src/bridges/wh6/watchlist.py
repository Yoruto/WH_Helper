"""WH6 desktop watchlist synchronization via verified main-window keyboard wizard."""

from __future__ import annotations

import time
import win32api
import win32con
import win32gui
import win32process

from bridges.wh6.executor import _EN_US_HKL, _WM_INPUTLANGCHANGEREQUEST, _send_unicode_char
from bridges.wh6.guard import WH6SafetyError, read_window_text, verify_simulation_process
from bridges.wh6.rpa_preflight import get_bounded_uia
from bridges.wh6.window import find_account_window, restore_and_focus
from contracts import WatchlistSyncResult


def _read_watchlist_codes(main_hwnd: int) -> set[str]:
    """Read visible contract codes/names from the WH6 main watchlist view via UIA (best effort)."""
    codes: set[str] = set()
    try:
        uia, client = get_bounded_uia()
        root = client.ElementFromHandle(main_hwnd)
        cond = client.CreatePropertyCondition(uia.UIA_ControlTypePropertyId, uia.UIA_ListItemControlTypeId)
        items = root.FindAll(uia.TreeScope_Descendants, cond)
        if not items:
            return codes
        for i in range(items.Length):
            item = items.GetElement(i)
            name = (item.CurrentName or "").strip()
            if name:
                codes.add(name.upper())
            children = item.FindAll(
                uia.TreeScope_Children,
                client.CreatePropertyCondition(uia.UIA_ControlTypePropertyId, uia.UIA_TextControlTypeId),
            )
            if children:
                for j in range(children.Length):
                    txt = (children.GetElement(j).CurrentName or "").strip()
                    if txt:
                        codes.add(txt.upper())
    except Exception:
        return set()
    return codes


def _find_keyboard_wizard(pid: int) -> int | None:
    found: list[int] = []

    def _cb(hwnd: int, _: object) -> bool:
        if win32process.GetWindowThreadProcessId(hwnd)[1] != pid:
            return True
        if not win32gui.IsWindowVisible(hwnd):
            return True
        if win32gui.GetClassName(hwnd) == "#32770" and read_window_text(hwnd).strip() == "":
            found.append(hwnd)
        return True

    win32gui.EnumWindows(_cb, None)
    return found[0] if found else None


def _is_pid_foreground(pid: int) -> bool:
    try:
        fg = win32gui.GetForegroundWindow()
        if not fg:
            return False
        return win32process.GetWindowThreadProcessId(fg)[1] == pid
    except Exception:
        return False


def _press_vk(vk: int, *, expected_pid: int | None = None) -> bool:
    if expected_pid is not None and not _is_pid_foreground(expected_pid):
        return False
    win32api.keybd_event(vk, 0, 0, 0)
    time.sleep(0.03)
    win32api.keybd_event(vk, 0, win32con.KEYEVENTF_KEYUP, 0)
    return True


def _press_alt_key(ch: str, *, expected_pid: int | None = None) -> bool:
    if expected_pid is not None and not _is_pid_foreground(expected_pid):
        return False
    vk = ord(ch.upper())
    win32api.keybd_event(win32con.VK_MENU, 0, 0, 0)
    win32api.keybd_event(vk, 0, 0, 0)
    time.sleep(0.03)
    win32api.keybd_event(vk, 0, win32con.KEYEVENTF_KEYUP, 0)
    win32api.keybd_event(win32con.VK_MENU, 0, win32con.KEYEVENTF_KEYUP, 0)
    return True


def sync_wh6_watchlist(
    contracts: list[str],
    *,
    to_wh6_code,
    pid: int | None = None,
) -> WatchlistSyncResult:
    """Add contracts to WH6 default watchlist via keyboard wizard + Alt+S."""
    info = verify_simulation_process(pid)

    # Close or minimize account window if it sits over main window
    acct_hwnd = find_account_window(info.pid)
    if acct_hwnd is not None and win32gui.IsWindowVisible(acct_hwnd):
        win32gui.ShowWindow(acct_hwnd, win32con.SW_MINIMIZE)
        time.sleep(0.15)

    restore_and_focus(info.main_hwnd)
    time.sleep(0.25)
    win32gui.PostMessage(info.main_hwnd, _WM_INPUTLANGCHANGEREQUEST, 0, _EN_US_HKL)
    time.sleep(0.1)

    added: list[str] = []
    skipped: list[str] = []
    failed: dict[str, str] = {}

    if not _is_pid_foreground(info.pid):
        return WatchlistSyncResult(
            ok=False,
            added=[],
            skipped=[],
            failed={c: "FOCUS_LOST" for c in contracts},
            message="WH6 watchlist sync aborted: WH6 main window lost foreground focus",
        )

    # Switch to watchlist view first so existing items can be read back and skipped
    _press_vk(win32con.VK_F6, expected_pid=info.pid)
    time.sleep(0.25)
    existing_codes = _read_watchlist_codes(info.main_hwnd)

    for contract in contracts:
        wh6_code = to_wh6_code(contract).strip()
        if not wh6_code:
            failed[contract] = "EMPTY_WH6_CODE"
            continue
        if existing_codes and wh6_code.upper() in existing_codes:
            skipped.append(contract)
            continue
        if not _is_pid_foreground(info.pid):
            failed[contract] = "FOCUS_LOST"
            continue

        # Clear any leftover wizard
        if _find_keyboard_wizard(info.pid) is not None:
            if not _press_vk(win32con.VK_ESCAPE, expected_pid=info.pid):
                failed[contract] = "FOCUS_LOST"
                continue
            time.sleep(0.15)

        focus_lost = False
        for ch in wh6_code:
            if not _is_pid_foreground(info.pid):
                focus_lost = True
                break
            _send_unicode_char(info.main_hwnd, ch)
            time.sleep(0.03)
        if focus_lost:
            failed[contract] = "FOCUS_LOST"
            continue
        time.sleep(0.25)

        wizard = _find_keyboard_wizard(info.pid)
        if wizard is None:
            failed[contract] = f"KEYBOARD_WIZARD_NOT_OPENED:{wh6_code}"
            continue

        # Enter jumps to intraday/kline chart for the matched contract
        if not _press_vk(win32con.VK_RETURN, expected_pid=info.pid):
            failed[contract] = "FOCUS_LOST"
            continue
        time.sleep(0.35)

        # Alt+S ("复制到自选") adds the active contract to WH6 watchlist
        if not _press_alt_key("S", expected_pid=info.pid):
            failed[contract] = "FOCUS_LOST"
            continue
        time.sleep(0.35)

        added.append(contract)

    # Switch to watchlist view (F6) and verify synced contracts via readback when available
    _press_vk(win32con.VK_F6, expected_pid=info.pid)
    time.sleep(0.3)
    verified_added: list[str] = []
    final_codes = _read_watchlist_codes(info.main_hwnd)
    if final_codes:
        for contract in added:
            wh6_code = to_wh6_code(contract).strip().upper()
            if wh6_code in final_codes:
                verified_added.append(contract)
            else:
                failed[contract] = f"READBACK_MISSING:{wh6_code}"
    else:
        verified_added = added

    return WatchlistSyncResult(
        ok=len(failed) == 0,
        added=verified_added,
        skipped=skipped,
        failed=failed,
        message=(f"WH6 watchlist synced: added={len(verified_added)}, skipped={len(skipped)}, failed={len(failed)}"),
    )
