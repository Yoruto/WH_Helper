"""Single-instance process lock keyed on app_root + state_file."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
from typing import Any

_BEIJING = timezone(timedelta(hours=8))
_ERROR_ALREADY_EXISTS = 183
_WH6_TERMINAL_MUTEX_NAME = "Local\\WH_Helper_WH6_Terminal"


class InstanceAlreadyRunningError(RuntimeError):
    """Raised when another process already holds the lock for the same target state file."""

    def __init__(self, message: str, *, lock_key: str = "", holder_info: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.lock_key = lock_key
        self.holder_info = holder_info or {}


@dataclass(frozen=True)
class LockIdentity:
    """Normalized identity describing a single-instance lock target."""

    key: str
    mutex_name: str
    target_path: Path
    meta_path: Path


def build_lock_identity(
    state_file: str | Path,
    *,
    app_root_dir: str | Path | None = None,
    lock_dir: str | Path | None = None,
) -> LockIdentity:
    """Derive a deterministic lock identity keyed solely on the normalized state_file path.

    ``app_root_dir`` is accepted for backward compatibility only; GUI and CLI targeting the
    same state file must always produce the exact same mutex name and POSIX lock path.
    """
    del app_root_dir
    resolved_state = Path(state_file).expanduser().resolve(strict=False)
    norm_state = os.path.normcase(str(resolved_state))
    digest = hashlib.sha256(norm_state.encode("utf-8")).hexdigest()[:24]
    meta_base = Path(lock_dir) if lock_dir is not None else (resolved_state.parent / ".locks")
    return LockIdentity(
        key=digest,
        mutex_name=f"Local\\WH_Helper_{digest}",
        target_path=resolved_state,
        meta_path=meta_base / f"{digest}.meta",
    )


def _read_holder_meta(meta_path: Path) -> dict[str, Any]:
    try:
        if not meta_path.is_file():
            return {}
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_holder_meta(meta_path: Path, identity: LockIdentity) -> None:
    try:
        meta_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "pid": os.getpid(),
            "started_at": datetime.now(_BEIJING).isoformat(timespec="seconds"),
            "state_file": str(identity.target_path),
            "lock_key": identity.key,
        }
        tmp = meta_path.with_suffix(f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, meta_path)
    except Exception:
        pass


def _remove_holder_meta(meta_path: Path) -> None:
    try:
        if meta_path.is_file():
            meta = _read_holder_meta(meta_path)
            if not meta or meta.get("pid") == os.getpid():
                meta_path.unlink(missing_ok=True)
    except Exception:
        pass


def build_wh6_terminal_lock_identity(
    *,
    lock_dir: str | Path | None = None,
) -> LockIdentity:
    """Derive a session-wide fixed lock identity for the shared WH6 simulation terminal."""
    base = Path(lock_dir) if lock_dir is not None else Path(tempfile.gettempdir())
    target = base / "wh6_terminal"
    return LockIdentity(
        key="wh6_terminal",
        mutex_name=_WH6_TERMINAL_MUTEX_NAME,
        target_path=target,
        meta_path=base / "wh_helper_wh6_terminal.meta",
    )


class InstanceLock:
    """OS-backed single-instance lock (Win32 named mutex on Windows, file lock elsewhere).

    Prevents two workbench processes from driving the same WH6 terminal / state file
    while allowing isolated targets (e.g. ``mock`` vs ``wh6``) to run in parallel.
    """

    def __init__(
        self,
        state_file: str | Path,
        *,
        app_root_dir: str | Path | None = None,
        lock_dir: str | Path | None = None,
        identity: LockIdentity | None = None,
    ) -> None:
        self.identity = (
            identity
            if identity is not None
            else build_lock_identity(
                state_file,
                app_root_dir=app_root_dir,
                lock_dir=lock_dir,
            )
        )
        self._mutex_handle: Any = None
        self._lock_fh: Any = None
        self._acquired = False

    @property
    def is_acquired(self) -> bool:
        return self._acquired

    def acquire(self) -> None:
        if self._acquired:
            return
        if os.name == "nt":
            self._acquire_windows_mutex()
        else:
            self._acquire_posix_file_lock()
        self._acquired = True
        _write_holder_meta(self.identity.meta_path, self.identity)

    def _raise_busy(self) -> None:
        holder = _read_holder_meta(self.identity.meta_path)
        pid_hint = f" (PID={holder['pid']})" if holder.get("pid") else ""
        if self.identity.key == "wh6_terminal":
            raise InstanceAlreadyRunningError(
                f"已有 WH_Helper 实例正在占用 WH6 模拟终端{pid_hint}",
                lock_key=self.identity.key,
                holder_info=holder,
            )
        raise InstanceAlreadyRunningError(
            f"已有 WH_Helper 实例正在使用同一状态文件: {self.identity.target_path}{pid_hint}",
            lock_key=self.identity.key,
            holder_info=holder,
        )

    def _acquire_windows_mutex(self) -> None:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.CreateMutexW(None, False, self.identity.mutex_name)
        last_err = ctypes.get_last_error()
        if not handle:
            raise OSError(last_err, f"CreateMutexW failed for {self.identity.mutex_name}")
        if last_err == _ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            self._raise_busy()
        self._mutex_handle = handle

    def _acquire_posix_file_lock(self) -> None:
        # Only invoked on POSIX platforms; typeshed on Windows omits flock/LOCK_EX/LOCK_NB.
        import fcntl

        lock_path = self.identity.meta_path.with_suffix(".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = lock_path.open("a+b")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)  # type: ignore[attr-defined]
        except BlockingIOError:
            fh.close()
            self._raise_busy()
        self._lock_fh = fh

    def release(self) -> None:
        if not self._acquired:
            return
        self._acquired = False
        _remove_holder_meta(self.identity.meta_path)
        if self._mutex_handle is not None:
            try:
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
                kernel32.CloseHandle.restype = wintypes.BOOL
                kernel32.CloseHandle(self._mutex_handle)
            finally:
                self._mutex_handle = None
        if self._lock_fh is not None:
            try:
                self._lock_fh.close()
            finally:
                self._lock_fh = None

    def __enter__(self) -> InstanceLock:
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


@dataclass(frozen=True)
class HolderProcessStatus:
    """Inspection result for the process currently holding an InstanceLock."""

    pid: int | None
    alive: bool
    is_wh_helper: bool
    visible_hwnd: int | None = None
    window_title: str = ""


_WH_HELPER_CMD_MARKERS = (
    "wh_helper",
    "run_wh6_workbench",
    "launch_green",
    "workbench",
)


def _is_wh_helper_process_info(name: str, cmdline: list[str]) -> bool:
    haystack = " ".join([name, *cmdline]).lower()
    if "wh_helper" in haystack or "run_wh6_workbench" in haystack or "launch_green" in haystack:
        return True
    if "python" in name.lower() and any(m in haystack for m in _WH_HELPER_CMD_MARKERS):
        return True
    return False


def _find_visible_window_for_pid(pid: int) -> tuple[int | None, str]:
    """Return (hwnd, title) of a visible top-level window owned by ``pid`` on Windows."""
    if os.name != "nt" or pid <= 0:
        return None, ""
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
    except Exception:
        return None, ""

    found: list[tuple[int, str]] = []
    enum_proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _callback(hwnd: int, _lparam: int) -> bool:
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            owner_pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner_pid))
            if int(owner_pid.value) != pid:
                return True
            length = int(user32.GetWindowTextLengthW(hwnd))
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value.strip()
            if title:
                found.append((int(hwnd), title))
        except Exception:
            pass
        return True

    try:
        user32.EnumWindows(enum_proc_type(_callback), 0)
    except Exception:
        return None, ""

    for hwnd, title in found:
        if "wh_helper" in title.lower():
            return hwnd, title
    return found[0] if found else (None, "")


def inspect_holder_process(holder_info: dict[str, Any] | None) -> HolderProcessStatus:
    """Inspect whether the lock holder PID is alive, belongs to WH_Helper, and has a visible window."""
    if not isinstance(holder_info, dict):
        return HolderProcessStatus(pid=None, alive=False, is_wh_helper=False)
    raw_pid = holder_info.get("pid")
    try:
        pid = int(raw_pid) if raw_pid is not None else None
    except (TypeError, ValueError):
        pid = None
    if pid is None or pid <= 0 or pid == os.getpid():
        return HolderProcessStatus(pid=pid, alive=False, is_wh_helper=False)

    try:
        import psutil
    except ImportError:
        return HolderProcessStatus(pid=pid, alive=False, is_wh_helper=False)

    try:
        proc = psutil.Process(pid)
        if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
            return HolderProcessStatus(pid=pid, alive=False, is_wh_helper=False)
        name = proc.name() or ""
        try:
            cmdline = proc.cmdline() or []
        except (psutil.AccessDenied, psutil.NoSuchProcess):
            cmdline = []
    except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
        return HolderProcessStatus(pid=pid, alive=False, is_wh_helper=False)

    is_wh = _is_wh_helper_process_info(name, cmdline)
    if not is_wh:
        return HolderProcessStatus(pid=pid, alive=True, is_wh_helper=False)

    hwnd, title = _find_visible_window_for_pid(pid)
    return HolderProcessStatus(
        pid=pid,
        alive=True,
        is_wh_helper=True,
        visible_hwnd=hwnd,
        window_title=title,
    )


def activate_holder_window(hwnd: int) -> bool:
    """Restore (if minimized) and bring an existing WH_Helper window to the foreground on Windows."""
    if os.name != "nt" or not hwnd:
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        sw_restore = 9
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, sw_restore)
        return bool(user32.SetForegroundWindow(hwnd))
    except Exception:
        return False


def terminate_stale_holder_process(pid: int, *, timeout: float = 3.0) -> bool:
    """Terminate a verified headless/zombie WH_Helper process (and its children) so locks are released."""
    status = inspect_holder_process({"pid": pid})
    if not (status.alive and status.is_wh_helper and status.visible_hwnd is None):
        return False
    try:
        import psutil
    except ImportError:
        return False

    try:
        proc = psutil.Process(pid)
        children = proc.children(recursive=True)
    except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
        return True

    targets = [*children, proc]
    for target in targets:
        try:
            target.terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            pass

    _, alive = psutil.wait_procs(targets, timeout=max(0.2, float(timeout) * 0.6))
    for target in alive:
        try:
            target.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            pass
    if alive:
        _, alive = psutil.wait_procs(alive, timeout=max(0.2, float(timeout) * 0.4))
    return all(t.pid != pid for t in alive)


def arm_process_exit_watchdog(exit_code: int, *, timeout_seconds: float = 3.0) -> Any:
    """Arm a daemon watchdog that forces ``os._exit`` if Python/Qt/COM teardown hangs after shutdown."""
    import logging
    import threading

    def _force_exit() -> None:
        try:
            logging.shutdown()
        except Exception:
            pass
        os._exit(int(exit_code))

    timer = threading.Timer(max(0.2, float(timeout_seconds)), _force_exit)
    timer.daemon = True
    timer.name = "wh-helper-exit-watchdog"
    timer.start()
    return timer
