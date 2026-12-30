"""WH6 simulation terminal launcher and automated login helper."""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any

import psutil
import win32api
import win32con
import win32gui
import win32process

try:
    import winreg
except ImportError:  # pragma: no cover
    winreg = None  # type: ignore[assignment]

from bridges.wh6.guard import (
    WH6ProcessInfo,
    WH6SafetyError,
    collapse_wh6_child_pids,
    read_window_text,
    verify_simulation_process,
)
from bridges.wh6.rpa_preflight import (
    is_trading_login_dialog_hwnd,
    is_window_responsive,
    safe_show_window_restore,
    send_message_timeout,
)
from bridges.wh6.window import close_order_small_windows, ensure_account_window, restore_and_focus
from contracts import BridgeError, resolve_app_path

_ACCT_EDIT_ID = 1001
_PWD_EDIT_ID = 1967
_CAPTCHA_EDIT_ID = 3824
_CAPTCHA_LABEL_ID = 3825
_LOGIN_BTN_ID = 1970
_STATUS_LABEL_ID = 2069


@dataclass(frozen=True)
class WH6Credentials:
    wh6_account: str
    wh6_password: str


def load_wh6_credentials(path: str | Path) -> WH6Credentials:
    """Load WH6 simulation login credentials from a local gitignored JSON file."""
    p = resolve_app_path(path)
    if not p.exists():
        raise BridgeError(
            f"未找到本地 WH6 模拟凭证文件: {p}（可参考 config/wh6_credentials.example.json 创建）",
            code="E_CREDENTIALS_MISSING",
        )
    raw = json.loads(p.read_text(encoding="utf-8-sig"))
    acct = str(raw.get("wh6_account") or "").strip()
    pwd = str(raw.get("wh6_password") or "")
    if not acct or not pwd:
        raise BridgeError("模拟凭证文件必须填写 wh6_account 与 wh6_password", code="E_CREDENTIALS_INVALID")
    return WH6Credentials(wh6_account=acct, wh6_password=pwd)


_SIM_HINTS = ("模拟", "sim", "demo", "test")
_LIVE_ONLY_HINTS = ("实盘",)


def _is_sim_hint(text: str) -> bool:
    low = text.lower()
    return any(tok in low for tok in _SIM_HINTS)


def _is_live_only_hint(text: str) -> bool:
    low = text.lower()
    return any(tok in low for tok in _LIVE_ONLY_HINTS) and not _is_sim_hint(low)


def _extract_exe_from_registry_value(raw_val: str) -> Path | None:
    text = (raw_val or "").strip()
    if not text:
        return None
    # Strip trailing icon index like ",0" and surrounding quotes
    text = re.sub(r",\s*-?\d+\s*$", "", text).strip().strip('"').strip("'")
    p = Path(text)
    if p.is_file() and p.name.lower() == "mytrader_wh.exe":
        return p
    if p.is_dir():
        cand = p / "mytrader_wh.exe"
        if cand.is_file():
            return cand
    if p.parent.is_dir():
        cand = p.parent / "mytrader_wh.exe"
        if cand.is_file():
            return cand
    return None


def _discover_wh6_from_registry() -> list[tuple[int, Path]]:
    """Scan Windows Uninstall registry keys for installed WH6 terminals (simulation prioritized)."""
    if winreg is None:
        return []
    found: list[tuple[int, Path]] = []
    roots = [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
    ]
    for hive, subkey in roots:
        try:
            key = winreg.OpenKey(hive, subkey)
        except OSError:
            continue
        try:
            idx = 0
            while True:
                try:
                    child_name = winreg.EnumKey(key, idx)
                except OSError:
                    break
                idx += 1
                try:
                    ckey = winreg.OpenKey(key, child_name)
                except OSError:
                    continue
                try:
                    vals: dict[str, str] = {}
                    for field in ("DisplayName", "InstallLocation", "DisplayIcon", "UninstallString"):
                        try:
                            val, _ = winreg.QueryValueEx(ckey, field)
                            if isinstance(val, str) and val.strip():
                                vals[field] = val.strip()
                        except OSError:
                            continue
                    display = vals.get("DisplayName", "")
                    joined = " ".join(vals.values()).lower()
                    if not any(k in joined for k in ("mytrader_wh", "wh6", "文华", "赢顺")):
                        continue
                    for field in ("DisplayIcon", "InstallLocation", "UninstallString"):
                        cand = _extract_exe_from_registry_value(vals.get(field, ""))
                        if cand is not None:
                            meta = f"{display} {cand}"
                            if _is_live_only_hint(meta):
                                continue
                            score = 100 if _is_sim_hint(meta) else 50
                            found.append((score, cand.resolve()))
                            break
                finally:
                    winreg.CloseKey(ckey)
        finally:
            winreg.CloseKey(key)
    return found


def _discover_wh6_from_shortcuts() -> list[tuple[int, Path]]:
    """Scan Desktop and Start Menu .lnk shortcuts targeting mytrader_wh.exe."""
    if os.name != "nt":
        return []
    try:
        import win32com.client

        shell = win32com.client.Dispatch("WScript.Shell")
    except Exception:
        return []
    candidate_dirs = [
        Path(os.environ.get("USERPROFILE", "")) / "Desktop",
        Path(os.environ.get("PUBLIC", r"C:\Users\Public")) / "Desktop",
        Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
    ]
    found: list[tuple[int, Path]] = []
    for base in candidate_dirs:
        if not str(base).strip() or not base.is_dir():
            continue
        try:
            lnk_files = list(base.rglob("*.lnk"))
        except OSError:
            continue
        for lnk in lnk_files:
            name_low = lnk.name.lower()
            if not any(k in name_low for k in ("wh6", "文华", "赢顺", "mytrader")):
                continue
            try:
                target = str(shell.CreateShortcut(str(lnk)).TargetPath or "").strip()
            except Exception:
                continue
            cand = _extract_exe_from_registry_value(target)
            if cand is None:
                continue
            meta = f"{lnk.name} {cand}"
            if _is_live_only_hint(meta):
                continue
            score = 90 if _is_sim_hint(meta) else 45
            found.append((score, cand.resolve()))
    return found


def _discover_wh6_from_common_dirs() -> list[tuple[int, Path]]:
    """Fast shallow scan of fixed Windows drives for common WH6 installation folders."""
    if os.name != "nt":
        return []
    found: list[tuple[int, Path]] = []
    drives: list[Path] = []
    try:
        for part in psutil.disk_partitions(all=False):
            if "fixed" in (part.opts or "").lower() or part.fstype:
                mp = Path(part.mountpoint)
                if mp.is_dir() and mp not in drives:
                    drives.append(mp)
    except Exception:
        drives = [Path(f"{d}:\\") for d in ("C", "D", "E", "F") if Path(f"{d}:\\").is_dir()]

    search_roots: list[Path] = []
    for drv in drives:
        search_roots.append(drv)
        for sub in ("Program Files", "Program Files (x86)", "Futures", "Software", "Soft"):
            p = drv / sub
            if p.is_dir():
                search_roots.append(p)

    for root in search_roots:
        try:
            entries = list(root.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not entry.is_dir():
                continue
            name_low = entry.name.lower()
            if not any(k in name_low for k in ("wh6", "文华", "赢顺", "wenhua")):
                continue
            cand = entry / "mytrader_wh.exe"
            if cand.is_file():
                meta = str(cand)
                if _is_live_only_hint(meta):
                    continue
                score = 80 if _is_sim_hint(meta) else 40
                found.append((score, cand.resolve()))
    return found


def discover_wh6_exe_paths() -> list[Path]:
    """Auto-discover installed WH6 simulation ``mytrader_wh.exe`` paths on the local Windows machine.

    Returns deduplicated existing paths sorted by confidence (simulation-labeled paths first).
    """
    scored: list[tuple[int, Path]] = []
    scored.extend(_discover_wh6_from_registry())
    scored.extend(_discover_wh6_from_shortcuts())
    scored.extend(_discover_wh6_from_common_dirs())
    scored.sort(key=lambda item: (-item[0], str(item[1]).lower()))
    deduped: list[Path] = []
    seen: set[str] = set()
    for _score, path in scored:
        key = str(path).lower()
        if key not in seen and path.is_file():
            seen.add(key)
            deduped.append(path)
    return deduped


def resolve_wh6_exe_path(
    exe_path: str | Path | None = None,
    *,
    credentials_file: str | Path | None = None,
) -> Path | None:
    """Resolve WH6 simulation executable path without relying on hardcoded dev-machine paths.

    Resolution order:
    1. Explicit ``exe_path`` argument (e.g. ``bridges.wh6.exe_path`` in ``config/runtime.json``).
    2. ``WH6_EXE_PATH`` environment variable.
    3. Optional ``exe_path`` field inside the local credentials file (``.local/wh6_credentials.json``).
    4. Executable path of an already running ``mytrader_wh.exe`` process.
    5. Local Windows auto-discovery (Uninstall registry, Start Menu/Desktop shortcuts, common drive folders).
    """
    if exe_path is not None and str(exe_path).strip():
        cand = Path(str(exe_path).strip())
        if cand.is_file():
            return cand
    env_exe = os.environ.get("WH6_EXE_PATH", "").strip()
    if env_exe:
        return Path(env_exe)
    if credentials_file is not None and str(credentials_file).strip():
        cred_path = resolve_app_path(credentials_file)
        if cred_path.is_file():
            try:
                raw = json.loads(cred_path.read_text(encoding="utf-8-sig"))
                cred_exe = str(raw.get("exe_path") or "").strip() if isinstance(raw, dict) else ""
                if cred_exe:
                    return Path(cred_exe)
            except Exception:
                pass
    for proc in psutil.process_iter(["name", "exe"]):
        try:
            if (proc.info.get("name") or "").lower() == "mytrader_wh.exe" and proc.info.get("exe"):
                return Path(str(proc.info["exe"]))
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    discovered = discover_wh6_exe_paths()
    if discovered:
        return discovered[0]
    if exe_path is not None and str(exe_path).strip():
        return Path(str(exe_path).strip())
    return None


def _find_wh6_pids() -> list[int]:
    pids: list[int] = []
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            if (proc.info.get("name") or "").lower() == "mytrader_wh.exe":
                pids.append(int(proc.info["pid"]))
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return pids


def _enum_visible_windows(pids: list[int]) -> list[tuple[int, str, str]]:
    if not pids:
        return []
    pid_set = set(pids)
    wins: list[tuple[int, str, str]] = []

    def _cb(hwnd: int, _: Any) -> bool:
        try:
            if win32process.GetWindowThreadProcessId(hwnd)[1] not in pid_set:
                return True
            if not win32gui.IsWindowVisible(hwnd):
                return True
            wins.append((hwnd, win32gui.GetClassName(hwnd), read_window_text(hwnd).strip()))
        except win32gui.error:
            pass
        return True

    try:
        win32gui.EnumWindows(_cb, None)
    except win32gui.error:
        pass
    return wins


def _collect_dialog_texts(hwnd: int) -> list[str]:
    texts: list[str] = []

    def _ccb(ch: int, _: Any) -> bool:
        try:
            txt = read_window_text(ch).strip()
            if txt:
                texts.append(txt)
        except win32gui.error:
            pass
        return True

    try:
        win32gui.EnumChildWindows(hwnd, _ccb, None)
    except win32gui.error:
        pass
    return texts


def _find_dialog_buttons(hwnd: int) -> dict[str, int]:
    buttons: dict[str, int] = {}

    def _ccb(ch: int, _: Any) -> bool:
        try:
            if win32gui.GetClassName(ch) == "Button":
                txt = read_window_text(ch).strip()
                if txt:
                    buttons[txt] = ch
        except win32gui.error:
            pass
        return True

    try:
        win32gui.EnumChildWindows(hwnd, _ccb, None)
    except win32gui.error:
        pass
    return buttons


def _dismiss_disclaimer_dialog(hwnd: int) -> bool:
    """Tick the WH6 disclaimer consent checkbox (if needed) and click '确定' (never '拒绝')."""
    buttons = _find_dialog_buttons(hwnd)
    ok_btn = buttons.get("确定") or buttons.get("关闭")
    if ok_btn is None or not win32gui.IsWindow(ok_btn):
        return False
    if not win32gui.IsWindowEnabled(ok_btn):
        chk_btn = next((ch for lbl, ch in buttons.items() if "我已知晓并同意" in lbl), None)
        if chk_btn is not None and win32gui.IsWindow(chk_btn):
            try:
                ok_chk, state = send_message_timeout(chk_btn, win32con.BM_GETCHECK, 0, 0, timeout_ms=2000)
                if ok_chk and state != win32con.BST_CHECKED:
                    win32gui.PostMessage(chk_btn, win32con.BM_CLICK, 0, 0)
                    wait_until = time.monotonic() + 0.4
                    while time.monotonic() < wait_until:
                        if win32gui.IsWindowEnabled(ok_btn):
                            break
                        time.sleep(0.03)
            except win32gui.error:
                return False
    if win32gui.IsWindowEnabled(ok_btn):
        win32gui.PostMessage(ok_btn, win32con.BM_CLICK, 0, 0)
        time.sleep(0.25)
        return True
    return False


_TRANSIENT_LOGIN_STATUS_KEYWORDS = ("网络", "连接", "超时", "服务器", "通信", "通讯", "重试")


def _handle_prompt_dialogs(wins: list[tuple[int, str, str]]) -> bool:
    """Dismiss known startup prompts (crash report, disclaimer, safe tips) and fail fast on fatal disk errors.

    Returns True if any startup prompt was acted on so callers can wait briefly before sending hotkeys.
    """
    from bridges.wh6.ui_tree import DialogObservation, PopupGuard, dismiss_dialog, load_ui_map

    acted = False
    guard: PopupGuard | None = None
    for hwnd, cls, title in wins:
        if cls != "#32770":
            continue
        if "免责声明及隐私政策" in title:
            if _dismiss_disclaimer_dialog(hwnd):
                acted = True
            continue
        if title == "提示":
            joined = "\n".join(_collect_dialog_texts(hwnd))
            if "硬盘可用空间不足" in joined:
                raise BridgeError("WH6 提示硬盘可用空间不足，请清理磁盘空间后重试", code="E_WH6_DISK_SPACE")
            if "没有正确退出" in joined:
                cancel_btn = win32gui.GetDlgItem(hwnd, win32con.IDCANCEL)
                if cancel_btn:
                    win32gui.PostMessage(cancel_btn, win32con.BM_CLICK, 0, 0)
                    time.sleep(0.3)
                    acted = True
                continue
        if is_trading_login_dialog_hwnd(hwnd):
            continue
        if "模拟" in title and "账户" in title:
            continue
        try:
            body_texts = tuple(_collect_dialog_texts(hwnd))
            buttons = _find_dialog_buttons(hwnd)
            if not title and not body_texts and not buttons:
                continue
            if guard is None:
                guard = PopupGuard(load_ui_map(), dismiss_fn=dismiss_dialog)
            obs = DialogObservation(
                hwnd=hwnd,
                title=title,
                class_name=cls,
                body_texts=body_texts,
                buttons=buttons,
                is_modal_blocking=True,
            )
            decisions = guard.sweep([obs], allow_expected_confirm=False)
            if any(dec.dismissed for dec in decisions):
                acted = True
        except Exception:
            continue
    return acted


def _find_main_window(wins: list[tuple[int, str, str]]) -> int | None:
    for hwnd, cls, title in wins:
        if cls.startswith("Afx:") and "wh6" in title.lower():
            return hwnd
    return None


def _find_login_dialog_controls(hwnd: int) -> dict[tuple[str, int], int]:
    found: dict[tuple[str, int], int] = {}

    def _ccb(ch: int, _: Any) -> bool:
        try:
            cid = win32gui.GetDlgCtrlID(ch)
            ccls = win32gui.GetClassName(ch)
            vis = win32gui.IsWindowVisible(ch)
        except win32gui.error:
            return True
        if vis and ccls == "Edit" and cid in (_ACCT_EDIT_ID, _PWD_EDIT_ID, _CAPTCHA_EDIT_ID):
            found[("Edit", cid)] = ch
        elif vis and ccls == "Button" and cid == _LOGIN_BTN_ID:
            found[("Button", cid)] = ch
        elif vis and ccls == "Static" and cid in (_CAPTCHA_LABEL_ID, _STATUS_LABEL_ID):
            found[("Static", cid)] = ch
        return True

    try:
        win32gui.EnumChildWindows(hwnd, _ccb, None)
    except win32gui.error:
        pass
    return found


def _find_trading_login_dialog(wins: list[tuple[int, str, str]]) -> tuple[int | None, dict[tuple[str, int], int]]:
    """Locate the WH6 trading account login dialog (#32770 opened via Ctrl+~)."""
    for hwnd, cls, _ in wins:
        if cls != "#32770":
            continue
        try:
            if win32gui.IsIconic(hwnd) and is_trading_login_dialog_hwnd(hwnd):
                safe_show_window_restore(hwnd)
                time.sleep(0.15)
        except win32gui.error:
            pass
        found = _find_login_dialog_controls(hwnd)
        if ("Edit", _PWD_EDIT_ID) in found and ("Button", _LOGIN_BTN_ID) in found:
            return hwnd, found
    return None, {}


def _is_hwnd_pid_foreground(hwnd: int) -> bool:
    try:
        fg = win32gui.GetForegroundWindow()
        if not fg:
            return False
        if fg == hwnd:
            return True
        target_pid = win32process.GetWindowThreadProcessId(hwnd)[1]
        fg_pid = win32process.GetWindowThreadProcessId(fg)[1]
        return bool(target_pid and target_pid == fg_pid)
    except win32gui.error:
        return False


def _send_key_combo(mod_vk: int | None, key_vk: int) -> None:
    if mod_vk is not None:
        scan_mod = win32api.MapVirtualKey(mod_vk, 0)
        win32api.keybd_event(mod_vk, scan_mod, 0, 0)
        time.sleep(0.02)
    scan_key = win32api.MapVirtualKey(key_vk, 0)
    win32api.keybd_event(key_vk, scan_key, 0, 0)
    time.sleep(0.05)
    win32api.keybd_event(key_vk, scan_key, win32con.KEYEVENTF_KEYUP, 0)
    if mod_vk is not None:
        time.sleep(0.02)
        scan_mod = win32api.MapVirtualKey(mod_vk, 0)
        win32api.keybd_event(mod_vk, scan_mod, win32con.KEYEVENTF_KEYUP, 0)


def _release_stale_modifiers() -> None:
    for vk in (win32con.VK_CONTROL, win32con.VK_MENU, win32con.VK_SHIFT):
        try:
            if win32api.GetAsyncKeyState(vk) & 0x8000:
                scan = win32api.MapVirtualKey(vk, 0)
                win32api.keybd_event(vk, scan, win32con.KEYEVENTF_KEYUP, 0)
        except Exception:
            pass


def _ensure_main_window_foreground(main_hwnd: int) -> bool:
    if not is_window_responsive(main_hwnd, timeout_ms=1000):
        return False
    for _ in range(2):
        restore_and_focus(main_hwnd)
        time.sleep(0.2)
        if _is_hwnd_pid_foreground(main_hwnd):
            return True
    return _is_hwnd_pid_foreground(main_hwnd)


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


def _find_toolbar_button_rect(main_hwnd: int, label: str) -> tuple[int, tuple[int, int, int, int]] | None:
    """Locate a visible Win32 ToolbarWindow32 button matching ``label`` and return (tb_hwnd, client_rect)."""
    tbs: list[int] = []

    def _ccb(ch: int, _: Any) -> bool:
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


def _find_popup_menu_hwnd(pid: int) -> int | None:
    """Locate a visible Win32 popup menu (#32768) owned by ``pid``."""
    found: list[int] = []

    def _mcb(hwnd: int, _: Any) -> bool:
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


def _read_menu_command_id(menu_hwnd: int, text_contains: str) -> int | None:
    """Read the command ID of an enabled menu item matching ``text_contains`` via MN_GETHMENU."""
    ok_hm, hmenu = send_message_timeout(menu_hwnd, _MN_GETHMENU, 0, 0, timeout_ms=1000)
    if not ok_hm or not hmenu:
        return None
    user32 = ctypes.windll.user32
    cnt = int(user32.GetMenuItemCount(ctypes.c_void_p(int(hmenu))))
    if cnt <= 0:
        return None
    for idx in range(cnt):
        buf = ctypes.create_unicode_buffer(128)
        user32.GetMenuStringW(ctypes.c_void_p(int(hmenu)), idx, buf, 128, win32con.MF_BYPOSITION)
        if text_contains not in buf.value:
            continue
        state = int(user32.GetMenuState(ctypes.c_void_p(int(hmenu)), idx, win32con.MF_BYPOSITION))
        if state == -1 or (state & _MF_GRAYED_OR_DISABLED):
            return None
        cmd_id = int(user32.GetMenuItemID(ctypes.c_void_p(int(hmenu)), idx))
        return cmd_id if cmd_id > 0 else None
    return None


def _dismiss_popup_menu(main_hwnd: int, menu_hwnd: int | None) -> None:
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


def _summon_login_dialog_via_account_menu(main_hwnd: int, *, wait_timeout: float = 1.0) -> bool:
    """Open WH6's trading login dialog via top menu '账户 -> 登录交易账户' (IME/hotkey-free)."""
    try:
        target_pid = win32process.GetWindowThreadProcessId(main_hwnd)[1]
        if not target_pid:
            return False
        hit = _find_toolbar_button_rect(main_hwnd, "账户")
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
                menu_hwnd = _find_popup_menu_hwnd(target_pid)
                if menu_hwnd is None:
                    time.sleep(0.05)
            if menu_hwnd is None:
                return False
            cmd_id = _read_menu_command_id(menu_hwnd, "登录交易账户")
        finally:
            if menu_hwnd is not None:
                _dismiss_popup_menu(main_hwnd, menu_hwnd)
                time.sleep(0.15)
        if cmd_id is None or cmd_id <= 0:
            return False
        win32gui.PostMessage(main_hwnd, win32con.WM_COMMAND, cmd_id, 0)
        return True
    except Exception:
        return False


def _open_trading_login_dialog(main_hwnd: int, *, attempt: int = 0) -> bool:
    """Bring verified WH6 main window to foreground and summon its trading login dialog.

    Prefers the top menu bar '账户 -> 登录交易账户' (via live command ID lookup) so IME/hotkeys
    cannot swallow the summon, falling back to Ctrl+~ (never Alt+1 / ORDER_SMALL_WINDOW).
    Returns True if a summon action was delivered to the foreground WH6 window,
    False if the window was not ready/foregrounded yet (so caller retries promptly).
    """
    if not _ensure_main_window_foreground(main_hwnd):
        return False
    _release_stale_modifiers()
    if attempt >= 1:
        # Clear any active WH6 search box, keyboard wizard, or dropdown that may block menu/hotkey input.
        _send_key_combo(None, win32con.VK_ESCAPE)
        time.sleep(0.15)
        if not _is_hwnd_pid_foreground(main_hwnd):
            restore_and_focus(main_hwnd)
            time.sleep(0.15)
    # Primary: explicit menu action '账户 -> 登录交易账户' (dynamic WM_COMMAND ID, IME-safe).
    if _summon_login_dialog_via_account_menu(main_hwnd):
        return True
    # Fallback: Ctrl+~ (ACCOUNT_WINDOW). Never fall back to Alt+1 (ORDER_SMALL_WINDOW).
    _send_key_combo(win32con.VK_CONTROL, 0xC0)
    return True


def _fill_win32_edit(edit_hwnd: int, text: str) -> None:
    from bridges.wh6.ui_input import _send_message_timeout

    _send_message_timeout(edit_hwnd, win32con.EM_SETSEL, 0, -1, timeout_ms=2000)
    _send_message_timeout(edit_hwnd, win32con.WM_CLEAR, 0, 0, timeout_ms=2000)
    for ch in text:
        _send_message_timeout(edit_hwnd, win32con.WM_CHAR, ord(ch), 0, timeout_ms=2000)


def _ensure_post_login_account_window(info: WH6ProcessInfo) -> None:
    """After login succeeds, close any stray '下单小窗口' and open '账户大窗口'."""
    try:
        close_order_small_windows(info.pid, wait_timeout=0.6)
        ensure_account_window(info.pid, open_if_missing=True, timeout=4.0)
    except Exception:
        # Never turn a verified successful login into a hard failure; Bridge/Recovery will retry opening the window.
        pass


_MAX_STARTUP_CRASH_RELAUNCHES = 3
_UPGRADE_EMPTY_PID_GRACE_SECONDS = 15.0


def _is_abnormal_exit_code(code: int | None) -> bool:
    if not isinstance(code, int) or isinstance(code, bool):
        return False
    # Ignore normal exit (0). Windows NTSTATUS crash codes are unsigned 0xC0000000+ (e.g. 0xC0000374 / 0xC0000005).
    return code != 0


def launch_and_login_wh6(
    *,
    exe_path: str | Path | None = None,
    credentials_file: str | Path = ".local/wh6_credentials.json",
    pid: int | None = None,
    timeout: float = 45.0,
) -> WH6ProcessInfo:
    """Ensure WH6 simulation terminal is running and logged in."""
    creds: WH6Credentials | None = None
    cred_path = resolve_app_path(credentials_file)
    if cred_path.exists():
        creds = load_wh6_credentials(cred_path)

    expected_acct = creds.wh6_account if creds is not None else None
    try:
        verified_existing = verify_simulation_process(pid, expected_account=expected_acct)
        _ensure_post_login_account_window(verified_existing)
        return verified_existing
    except WH6SafetyError as exc:
        if exc.code == "E_WH6_ACCOUNT_MISMATCH":
            raise BridgeError(str(exc), code="E_WH6_ACCOUNT_MISMATCH") from exc

    if creds is None:
        creds = load_wh6_credentials(cred_path)
    expected_acct = creds.wh6_account

    existing_pids = collapse_wh6_child_pids(_find_wh6_pids())
    target_pid: int | None
    spawned_proc: Any = None
    exe: Path | None = None
    if pid is not None and pid in existing_pids:
        # Original process is still alive (logged out / disconnected) -> operate on it, do not spawn a duplicate.
        target_pid = pid
    else:
        # Original PID is dead/absent -> rediscover candidate process or spawn a fresh one.
        if len(existing_pids) > 1:
            raise BridgeError(
                f"发现多个 mytrader_wh.exe 候选进程 {existing_pids}，无法唯一确认目标终端，请人工确认",
                code="E_WH6_AMBIGUOUS_PROCESS",
            )
        if len(existing_pids) == 1:
            target_pid = existing_pids[0]
        else:
            exe = resolve_wh6_exe_path(exe_path, credentials_file=cred_path)
            if exe is None or not exe.exists():
                raise BridgeError(
                    "未配置或未找到 WH6 模拟版可执行文件 (mytrader_wh.exe)："
                    "请在 config/runtime.json 的 bridges.wh6.exe_path、"
                    ".local/wh6_credentials.json 的 exe_path 或环境变量 WH6_EXE_PATH 中指定，"
                    "或先手动启动文华6模拟版。" + (f" (当前配置: {exe})" if exe is not None else ""),
                    code="E_WH6_EXE_NOT_FOUND",
                )
            spawned_proc = subprocess.Popen([str(exe)], cwd=str(exe.parent))
            spawned_pid = getattr(spawned_proc, "pid", None)
            target_pid = int(spawned_pid) if isinstance(spawned_pid, int) and spawned_pid > 0 else None

    deadline = time.monotonic() + timeout
    login_submitted = False
    login_submitted_at = 0.0
    login_dlg_absent_since = 0.0
    multi_pid_since = 0.0
    no_pid_since = 0.0
    crash_relaunch_count = 0
    last_hotkey_at = 0.0
    next_hotkey_wait = 0.0
    hotkey_attempt = 0
    last_wins: list[tuple[int, str, str]] = []

    while time.monotonic() < deadline:
        now_mono = time.monotonic()
        live_pids = collapse_wh6_child_pids(_find_wh6_pids())
        if target_pid is not None:
            if target_pid in live_pids:
                pids = [target_pid]
                multi_pid_since = 0.0
                no_pid_since = 0.0
            else:
                target_pid = None
                pids = live_pids
        else:
            pids = live_pids

        if not pids:
            if no_pid_since <= 0.0:
                no_pid_since = now_mono
            poll_fn = getattr(spawned_proc, "poll", None) if spawned_proc is not None else None
            exit_code = poll_fn() if callable(poll_fn) else None
            crashed = _is_abnormal_exit_code(exit_code)
            empty_long_enough = (now_mono - no_pid_since) >= _UPGRADE_EMPTY_PID_GRACE_SECONDS
            if (
                not login_submitted
                and (crashed or empty_long_enough)
                and crash_relaunch_count < _MAX_STARTUP_CRASH_RELAUNCHES
                and (deadline - now_mono) > 2.0
            ):
                if exe is None:
                    exe = resolve_wh6_exe_path(exe_path, credentials_file=cred_path)
                if exe is not None and exe.exists():
                    crash_relaunch_count += 1
                    time.sleep(0.6)
                    spawned_proc = subprocess.Popen([str(exe)], cwd=str(exe.parent))
                    spawned_pid = getattr(spawned_proc, "pid", None)
                    target_pid = int(spawned_pid) if isinstance(spawned_pid, int) and spawned_pid > 0 else None
                    no_pid_since = 0.0
                    multi_pid_since = 0.0
                    login_dlg_absent_since = 0.0
                    hotkey_attempt = 0
                    next_hotkey_wait = 0.0
                    last_hotkey_at = 0.0
                    continue
        else:
            no_pid_since = 0.0

        if target_pid is None and len(pids) > 1:
            if multi_pid_since <= 0.0:
                multi_pid_since = now_mono
            if (now_mono - multi_pid_since) >= 2.5:
                raise BridgeError(
                    f"发现多个 mytrader_wh.exe 候选进程 {pids}，无法唯一确认目标终端，请人工确认",
                    code="E_WH6_AMBIGUOUS_PROCESS",
                )
            time.sleep(0.25)
            continue
        multi_pid_since = 0.0

        verify_pid = target_pid if target_pid is not None else (pids[0] if len(pids) == 1 else None)
        if verify_pid is not None:
            try:
                verified = verify_simulation_process(verify_pid, expected_account=expected_acct)
                _ensure_post_login_account_window(verified)
                return verified
            except WH6SafetyError as exc:
                if exc.code == "E_WH6_ACCOUNT_MISMATCH":
                    raise BridgeError(str(exc), code="E_WH6_ACCOUNT_MISMATCH") from exc

        wins = _enum_visible_windows(pids)
        last_wins = wins
        if _handle_prompt_dialogs(wins):
            # Give newly dismissed startup modal dialogs a moment to close before sending hotkeys.
            time.sleep(0.35)
            continue

        if verify_pid is not None and any(
            cls == "#32770" and "下单小窗口" in title and not is_trading_login_dialog_hwnd(hwnd)
            for hwnd, cls, title in wins
        ):
            if close_order_small_windows(verify_pid, wait_timeout=0.3) > 0:
                time.sleep(0.15)
                continue

        dlg_hwnd, ctrls = _find_trading_login_dialog(wins)
        if dlg_hwnd is not None:
            login_dlg_absent_since = 0.0
            hotkey_attempt = 0
            next_hotkey_wait = 0.0
            if ("Edit", _CAPTCHA_EDIT_ID) in ctrls or ("Static", _CAPTCHA_LABEL_ID) in ctrls:
                raise BridgeError(
                    "WH6 登录界面出现验证码，请手动完成登录后重试",
                    code="E_CAPTCHA_REQUIRED",
                )
            if login_submitted and (now_mono - login_submitted_at) >= 12.0:
                # Login dialog stayed open without terminal error -> retry submit once server/UI settles.
                login_submitted = False
            if not login_submitted:
                acct_hwnd = ctrls.get(("Edit", _ACCT_EDIT_ID))
                if acct_hwnd is not None:
                    _fill_win32_edit(acct_hwnd, creds.wh6_account)
                _fill_win32_edit(ctrls[("Edit", _PWD_EDIT_ID)], creds.wh6_password)
                restore_and_focus(dlg_hwnd)
                time.sleep(0.1)
                win32gui.PostMessage(ctrls[("Button", _LOGIN_BTN_ID)], win32con.BM_CLICK, 0, 0)
                login_submitted = True
                login_submitted_at = time.monotonic()
            else:
                status_hwnd = ctrls.get(("Static", _STATUS_LABEL_ID))
                if status_hwnd is not None:
                    status_text = read_window_text(status_hwnd).strip()
                    if any(tok in status_text for tok in ("错误", "失败", "无效")):
                        if any(tok in status_text for tok in _TRANSIENT_LOGIN_STATUS_KEYWORDS):
                            raise BridgeError(
                                f"WH6 登录遭遇临时网络/服务异常: {status_text}",
                                code="E_WH6_LOGIN_TRANSIENT",
                            )
                        raise BridgeError(f"WH6 自动登录失败: {status_text}", code="E_WH6_LOGIN_FAILED")
        elif login_submitted:
            if login_dlg_absent_since <= 0.0:
                login_dlg_absent_since = now_mono
            elif (now_mono - login_dlg_absent_since) >= 5.0:
                # Dialog closed without completing login -> allow reopening login dialog via Ctrl+~.
                login_submitted = False
                login_dlg_absent_since = 0.0
        else:
            main_hwnd = _find_main_window(wins)
            if main_hwnd is not None and (now_mono - last_hotkey_at) >= next_hotkey_wait:
                sent = _open_trading_login_dialog(main_hwnd, attempt=hotkey_attempt)
                last_hotkey_at = time.monotonic()
                if sent:
                    hotkey_attempt += 1
                    next_hotkey_wait = 2.5
                else:
                    next_hotkey_wait = 0.8

        time.sleep(0.4)

    extra_dialogs = [
        title for _h, cls, title in last_wins if cls == "#32770" and title and not ("模拟" in title and "账户" in title)
    ]
    diag = f"（当前可见弹窗: {', '.join(extra_dialogs[:3])}）" if extra_dialogs else ""
    raise BridgeError(f"等待 WH6 模拟版登录超时 ({timeout}s){diag}", code="E_WH6_LOGIN_TIMEOUT")
