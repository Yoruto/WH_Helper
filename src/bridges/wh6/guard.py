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

_USER32 = ctypes.WinDLL('user32', use_last_error=True)
_USER32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]

_VERSION_RE = re.compile(r'(?i)wh6.{0,12}?ver([0-9]+(?:[.][0-9]+){1,3})')
_MASKED_ACCOUNT_RE = re.compile(r'([0-9]+[*]{2,}[0-9]+)')
_EQUITY_RE = re.compile(r'账户权益\s*[:：]\s*([+-]?[0-9,]+(?:\.[0-9]+)?)')
_AVAILABLE_RE = re.compile(r'可用资金\s*[:：]\s*([+-]?[0-9,]+(?:\.[0-9]+)?)')
_RISK_RE = re.compile(r'资金使用率\s*[:：]\s*([+-]?[0-9,]+(?:\.[0-9]+)?)%?')


class WH6SafetyError(RuntimeError):
    """Raised when the target process or window cannot be verified as a WH6 simulation terminal."""


@dataclass(frozen=True)
class WH6ProcessInfo:
    pid: int
    exe_path: str
    main_hwnd: int
    wh6_version: str
    masked_account: str
    caption: str


def read_window_text(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(512)
    ctypes.set_last_error(0)
    count = _USER32.GetWindowTextW(hwnd, buf, len(buf))
    if not count and ctypes.get_last_error():
        return ''
    return buf.value


def _parse_decimal(text: str | None) -> Decimal | None:
    if not text:
        return None
    cleaned = text.replace(',', '').strip()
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
        'wh6_version': ver_match.group(1) if ver_match else None,
        'masked_account': acct_match.group(1) if acct_match else None,
        'equity': _parse_decimal(eq_match.group(1)) if eq_match else None,
        'available': _parse_decimal(avail_match.group(1)) if avail_match else None,
        'risk_ratio_pct': risk_pct,
        'risk_ratio': (risk_pct / Decimal('100')) if risk_pct is not None else None,
    }


def _find_wh6_pids() -> list[int]:
    pids: list[int] = []
    for proc in psutil.process_iter(['pid', 'name']):
        try:
            name = (proc.info.get('name') or '').lower()
            if name == 'mytrader_wh.exe':
                pids.append(int(proc.info['pid']))
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return pids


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
        candidates = _find_wh6_pids()
        if not candidates:
            raise WH6SafetyError('未找到运行中的 mytrader_wh.exe 进程')
        if len(candidates) > 1:
            raise WH6SafetyError(f'发现多个 mytrader_wh.exe 进程 {candidates}，请显式指定 pid')
        pid = candidates[0]

    try:
        proc = psutil.Process(pid)
        exe_path = proc.exe()
    except (psutil.NoSuchProcess, psutil.AccessDenied) as exc:
        raise WH6SafetyError(f'无法访问进程 {pid}: {exc}') from exc

    if Path(exe_path).name.lower() != 'mytrader_wh.exe':
        raise WH6SafetyError(f'进程 {pid} 不是 mytrader_wh.exe: {exe_path}')

    matches: list[tuple[int, str, dict[str, Any]]] = []

    def _enum_cb(hwnd: int, _: Any) -> None:
        if win32process.GetWindowThreadProcessId(hwnd)[1] != pid:
            return
        if not win32gui.IsWindowVisible(hwnd):
            return
        text = read_window_text(hwnd)
        if not text:
            return
        parsed = parse_main_caption_funds(text)
        if parsed['wh6_version'] and '模拟' in text and parsed['masked_account']:
            matches.append((hwnd, text, parsed))

    win32gui.EnumWindows(_enum_cb, None)
    if not matches:
        raise WH6SafetyError(f'进程 {pid} 未找到带“模拟”标志与版本号的 WH6 主窗口，拒绝继续')

    main_hwnd, caption_text, parsed = matches[0]
    masked_account = str(parsed['masked_account'])
    if expected_account and not _masked_account_matches(masked_account, expected_account):
        raise WH6SafetyError(
            f'进程 {pid} 模拟账号 {masked_account} 与预期账号不匹配，拒绝继续'
        )
    return WH6ProcessInfo(
        pid=pid,
        exe_path=exe_path,
        main_hwnd=main_hwnd,
        wh6_version=str(parsed['wh6_version']),
        masked_account=masked_account,
        caption=caption_text,
    )
