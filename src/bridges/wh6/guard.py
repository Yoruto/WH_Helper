"""Simulation-only safety guard and main-caption parser for WH6."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import ctypes
from ctypes import wintypes
import re
from pathlib import Path
from typing import Any

import psutil
import win32gui
import win32process

_USER32 = ctypes.WinDLL("user32", use_last_error=True)
_USER32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]

_VERSION_RE = re.compile(r"(?i)wh6.{0,12}?ver([0-9]+(?:[.][0-9]+){1,3})")
_MASKED_ACCOUNT_RE = re.compile(r"([0-9]+[*]{2,}[0-9]+)")
_EQUITY_RE = re.compile(r"账户权益\s*[:：]\s*([+-]?[0-9,]+(?:\.[0-9]+)?)")
_AVAILABLE_RE = re.compile(r"可用资金\s*[:：]\s*([+-]?[0-9,]+(?:\.[0-9]+)?)")
_RISK_RE = re.compile(r"资金使用率\s*[:：]\s*([+-]?[0-9,]+(?:\.[0-9]+)?)%?")


class WH6SafetyError(RuntimeError):
    """Raised when the target process or window cannot be verified as a WH6 simulation terminal."""

    def __init__(self, message: str, *, code: str = "E_WH6_SAFETY", send_possible: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.send_possible = send_possible


@dataclass(frozen=True)
class WH6ProcessInfo:
    pid: int
    exe_path: str
    main_hwnd: int
    wh6_version: str
    masked_account: str
    caption: str


@dataclass(frozen=True)
class WH6AccountProbe:
    """Read-only probe result describing WH6 process & user account connection state."""

    process_running: bool
    account_logged_in: bool
    account_matched: bool
    simulation_verified: bool
    pid: int | None = None
    candidate_pids: tuple[int, ...] = ()
    exe_path: str | None = None
    main_hwnd: int | None = None
    wh6_version: str | None = None
    masked_account: str | None = None
    expected_account: str | None = None
    caption: str = ""
    login_dialog_open: bool = False
    account_window_open: bool = False
    account_window_minimized: bool = False
    equity: Decimal | None = None
    available: Decimal | None = None
    risk_ratio: Decimal | None = None
    message: str = ""


_LOGIN_PWD_EDIT_ID = 1967
_LOGIN_BTN_ID = 1970


def _is_trading_login_dialog(hwnd: int) -> bool:
    """Return True when a visible #32770 dialog matches the WH6 trading account login dialog."""
    has_pwd = False
    has_btn = False

    def _ccb(ch: int, _: Any) -> bool:
        nonlocal has_pwd, has_btn
        try:
            if not win32gui.IsWindowVisible(ch):
                return True
            cid = win32gui.GetDlgCtrlID(ch)
            cls = win32gui.GetClassName(ch)
        except win32gui.error:
            return True
        if cls == "Edit" and cid == _LOGIN_PWD_EDIT_ID:
            has_pwd = True
        elif cls == "Button" and cid == _LOGIN_BTN_ID:
            has_btn = True
        return not (has_pwd and has_btn)

    try:
        win32gui.EnumChildWindows(hwnd, _ccb, None)
    except win32gui.error:
        return False
    return has_pwd and has_btn


def inspect_wh6_account_connection(
    pid: int | None = None,
    *,
    expected_account: str | None = None,
) -> WH6AccountProbe:
    """Inspect whether WH6 is running and actively connected to a user simulation account."""
    if pid is None:
        candidates = collapse_wh6_child_pids(_find_wh6_pids())
        if not candidates:
            return WH6AccountProbe(
                process_running=False,
                account_logged_in=False,
                account_matched=False,
                simulation_verified=False,
                expected_account=expected_account,
                message="未找到运行中的 mytrader_wh.exe 进程",
            )
        if len(candidates) > 1:
            return WH6AccountProbe(
                process_running=True,
                account_logged_in=False,
                account_matched=False,
                simulation_verified=False,
                candidate_pids=tuple(candidates),
                expected_account=expected_account,
                message=f"发现多个 mytrader_wh.exe 进程 {candidates}，请显式指定 pid",
            )
        pid = candidates[0]

    try:
        proc = psutil.Process(pid)
        exe_path = proc.exe()
    except (psutil.NoSuchProcess, psutil.AccessDenied) as exc:
        return WH6AccountProbe(
            process_running=False,
            account_logged_in=False,
            account_matched=False,
            simulation_verified=False,
            pid=pid,
            expected_account=expected_account,
            message=f"无法访问进程 {pid}: {exc}",
        )

    if Path(exe_path).name.lower() != "mytrader_wh.exe":
        return WH6AccountProbe(
            process_running=False,
            account_logged_in=False,
            account_matched=False,
            simulation_verified=False,
            pid=pid,
            exe_path=exe_path,
            expected_account=expected_account,
            message=f"进程 {pid} 不是 mytrader_wh.exe: {exe_path}",
        )

    logged_in_matches: list[tuple[int, str, dict[str, Any]]] = []
    sim_main_windows: list[tuple[int, str, dict[str, Any]]] = []
    wh6_main_windows: list[tuple[int, str, dict[str, Any]]] = []
    account_hwnds: list[int] = []
    login_dialog_open = False

    def _enum_cb(hwnd: int, _: Any) -> None:
        nonlocal login_dialog_open
        if win32process.GetWindowThreadProcessId(hwnd)[1] != pid:
            return
        if not win32gui.IsWindowVisible(hwnd):
            return
        try:
            cls = win32gui.GetClassName(hwnd)
        except win32gui.error:
            cls = ""
        text = read_window_text(hwnd)
        if cls == "#32770":
            if "模拟" in text and "账户" in text:
                account_hwnds.append(hwnd)
            elif not login_dialog_open and _is_trading_login_dialog(hwnd):
                login_dialog_open = True
        if not text:
            return
        parsed = parse_main_caption_funds(text)
        if parsed["wh6_version"] or "wh6" in text.lower():
            wh6_main_windows.append((hwnd, text, parsed))
            if "模拟" in text:
                sim_main_windows.append((hwnd, text, parsed))
                if parsed["wh6_version"] and parsed["masked_account"]:
                    logged_in_matches.append((hwnd, text, parsed))

    win32gui.EnumWindows(_enum_cb, None)

    acct_hwnd = account_hwnds[0] if account_hwnds else None
    acct_minimized = bool(acct_hwnd and win32gui.IsIconic(acct_hwnd))

    if logged_in_matches:
        main_hwnd, caption_text, parsed = logged_in_matches[0]
        masked_account = str(parsed["masked_account"])
        matched = True
        msg = f"已连接用户账户 {masked_account}"
        if expected_account and not _masked_account_matches(masked_account, expected_account):
            matched = False
            msg = f"进程 {pid} 登录账号 {masked_account} 与预期账号不匹配"
        return WH6AccountProbe(
            process_running=True,
            account_logged_in=True,
            account_matched=matched,
            simulation_verified=True,
            pid=pid,
            candidate_pids=(pid,),
            exe_path=exe_path,
            main_hwnd=main_hwnd,
            wh6_version=str(parsed["wh6_version"]),
            masked_account=masked_account,
            expected_account=expected_account,
            caption=caption_text,
            login_dialog_open=login_dialog_open,
            account_window_open=acct_hwnd is not None,
            account_window_minimized=acct_minimized,
            equity=parsed.get("equity"),
            available=parsed.get("available"),
            risk_ratio=parsed.get("risk_ratio"),
            message=msg,
        )

    if sim_main_windows:
        main_hwnd, caption_text, parsed = sim_main_windows[0]
        msg = (
            f"进程 {pid} 已打开 WH6 登录窗口，请完成用户交易账户登录"
            if login_dialog_open
            else f"进程 {pid} 已打开 WH6 模拟主窗口，但尚未登录用户交易账户"
        )
        return WH6AccountProbe(
            process_running=True,
            account_logged_in=False,
            account_matched=False,
            simulation_verified=True,
            pid=pid,
            candidate_pids=(pid,),
            exe_path=exe_path,
            main_hwnd=main_hwnd,
            wh6_version=str(parsed["wh6_version"]) if parsed.get("wh6_version") else None,
            expected_account=expected_account,
            caption=caption_text,
            login_dialog_open=login_dialog_open,
            account_window_open=acct_hwnd is not None,
            account_window_minimized=acct_minimized,
            message=msg,
        )

    if wh6_main_windows:
        main_hwnd, caption_text, parsed = wh6_main_windows[0]
        msg = (
            f"进程 {pid} 已打开 WH6，但尚未登录模拟交易账户（登录窗口待完成）"
            if login_dialog_open
            else f"进程 {pid} 已打开 WH6 主窗口，但未检测到已登录的模拟交易账户"
        )
        return WH6AccountProbe(
            process_running=True,
            account_logged_in=False,
            account_matched=False,
            simulation_verified=False,
            pid=pid,
            candidate_pids=(pid,),
            exe_path=exe_path,
            main_hwnd=main_hwnd,
            wh6_version=str(parsed["wh6_version"]) if parsed.get("wh6_version") else None,
            expected_account=expected_account,
            caption=caption_text,
            login_dialog_open=login_dialog_open,
            account_window_open=acct_hwnd is not None,
            account_window_minimized=acct_minimized,
            message=msg,
        )

    return WH6AccountProbe(
        process_running=True,
        account_logged_in=False,
        account_matched=False,
        simulation_verified=False,
        pid=pid,
        candidate_pids=(pid,),
        exe_path=exe_path,
        expected_account=expected_account,
        login_dialog_open=login_dialog_open,
        account_window_open=acct_hwnd is not None,
        account_window_minimized=acct_minimized,
        message=f"进程 {pid} 未找到带“模拟”标志与版本号的 WH6 主窗口",
    )


def read_window_text(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(512)
    ctypes.set_last_error(0)
    count = _USER32.GetWindowTextW(hwnd, buf, len(buf))
    if not count and ctypes.get_last_error():
        return ""
    return buf.value


def _parse_decimal(text: str | None) -> Decimal | None:
    if not text:
        return None
    cleaned = text.replace(",", "").strip()
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return None


def parse_main_caption_funds(caption_text: str) -> dict[str, Any]:
    """Extract version, masked account, and funds summary from the WH6 main window caption."""
    ver_match = _VERSION_RE.search(caption_text)
    acct_match = _MASKED_ACCOUNT_RE.search(caption_text)
    eq_match = _EQUITY_RE.search(caption_text)
    avail_match = _AVAILABLE_RE.search(caption_text)
    risk_match = _RISK_RE.search(caption_text)

    risk_pct = _parse_decimal(risk_match.group(1)) if risk_match else None
    return {
        "wh6_version": ver_match.group(1) if ver_match else None,
        "masked_account": acct_match.group(1) if acct_match else None,
        "equity": _parse_decimal(eq_match.group(1)) if eq_match else None,
        "available": _parse_decimal(avail_match.group(1)) if avail_match else None,
        "risk_ratio_pct": risk_pct,
        "risk_ratio": (risk_pct / Decimal("100")) if risk_pct is not None else None,
    }


def _find_wh6_pids() -> list[int]:
    pids: list[int] = []
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            name = (proc.info.get("name") or "").lower()
            if name == "mytrader_wh.exe":
                pids.append(int(proc.info["pid"]))
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return pids


def collapse_wh6_child_pids(pids: list[int]) -> list[int]:
    """Exclude WH6 child processes whose parent PID is also in `pids`.

    WH6 (e.g. Ver6.8.977) can briefly spawn a short-lived same-name helper child process
    during startup; keeping only root PIDs avoids false E_WH6_AMBIGUOUS_PROCESS alerts
    while preserving strict rejection when two independent terminals are running.
    """
    if len(pids) <= 1:
        return list(pids)
    pid_set = {int(p) for p in pids}
    roots: list[int] = []
    for p in pids:
        pid_int = int(p)
        try:
            ppid = int(psutil.Process(pid_int).ppid())
        except (psutil.NoSuchProcess, psutil.AccessDenied, ValueError, TypeError):
            roots.append(pid_int)
            continue
        if ppid in pid_set and ppid != pid_int:
            continue
        roots.append(pid_int)
    return roots if roots else list(pids)


def find_wh6_root_pids() -> list[int]:
    """Return running `mytrader_wh.exe` root PIDs after collapsing in-tree child helpers."""
    return collapse_wh6_child_pids(_find_wh6_pids())


def _masked_account_matches(masked: str, expected: str) -> bool:
    """Return True when a WH6 masked account (e.g. ``1234****78``) matches ``expected``."""
    m = masked.strip()
    e = expected.strip()
    if not m or not e:
        return False
    if m == e:
        return True
    if "*" not in m:
        return False
    parts = [p for p in re.split(r"\*+", m) if p]
    if not parts:
        return False
    prefix = m.split("*", 1)[0]
    suffix = m.rsplit("*", 1)[-1]
    if prefix and not e.startswith(prefix):
        return False
    if suffix and not e.endswith(suffix):
        return False
    return len(e) >= len(prefix) + len(suffix)


def verify_simulation_process(
    pid: int | None = None,
    *,
    expected_account: str | None = None,
) -> WH6ProcessInfo:
    """Verify the target process is a running WH6 simulation terminal and return its info."""
    if pid is None:
        candidates = collapse_wh6_child_pids(_find_wh6_pids())
        if not candidates:
            raise WH6SafetyError("未找到运行中的 mytrader_wh.exe 进程", code="E_WH6_NO_PROCESS")
        if len(candidates) > 1:
            raise WH6SafetyError(
                f"发现多个 mytrader_wh.exe 进程 {candidates}，请显式指定 pid", code="E_WH6_AMBIGUOUS_PROCESS"
            )
        pid = candidates[0]

    try:
        proc = psutil.Process(pid)
        exe_path = proc.exe()
    except (psutil.NoSuchProcess, psutil.AccessDenied) as exc:
        raise WH6SafetyError(f"无法访问进程 {pid}: {exc}") from exc

    if Path(exe_path).name.lower() != "mytrader_wh.exe":
        raise WH6SafetyError(f"进程 {pid} 不是 mytrader_wh.exe: {exe_path}")

    matches: list[tuple[int, str, dict[str, Any]]] = []
    sim_main_windows: list[tuple[int, str, dict[str, Any]]] = []

    def _enum_cb(hwnd: int, _: Any) -> None:
        if win32process.GetWindowThreadProcessId(hwnd)[1] != pid:
            return
        if not win32gui.IsWindowVisible(hwnd):
            return
        text = read_window_text(hwnd)
        if not text:
            return
        parsed = parse_main_caption_funds(text)
        if parsed["wh6_version"] and "模拟" in text:
            sim_main_windows.append((hwnd, text, parsed))
            if parsed["masked_account"]:
                matches.append((hwnd, text, parsed))

    win32gui.EnumWindows(_enum_cb, None)
    if not matches:
        if sim_main_windows:
            raise WH6SafetyError(
                f"进程 {pid} 已打开 WH6 模拟主窗口，但尚未登录用户交易账户", code="E_WH6_NOT_LOGGED_IN"
            )
        raise WH6SafetyError(
            f"进程 {pid} 未找到带“模拟”标志与版本号的 WH6 主窗口，拒绝继续", code="E_WH6_NOT_SIMULATION"
        )

    main_hwnd, caption_text, parsed = matches[0]
    masked_account = str(parsed["masked_account"])
    if expected_account and not _masked_account_matches(masked_account, expected_account):
        raise WH6SafetyError(
            f"进程 {pid} 模拟账号 {masked_account} 与预期账号不匹配，拒绝继续",
            code="E_WH6_ACCOUNT_MISMATCH",
        )
    return WH6ProcessInfo(
        pid=pid,
        exe_path=exe_path,
        main_hwnd=main_hwnd,
        wh6_version=str(parsed["wh6_version"]),
        masked_account=masked_account,
        caption=caption_text,
    )
