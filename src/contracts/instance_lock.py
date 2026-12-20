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
    """Derive a deterministic lock identity from app_root and resolved state_file."""
    resolved_state = Path(state_file).expanduser().resolve(strict=False)
    resolved_root = (
        Path(app_root_dir).expanduser().resolve(strict=False) if app_root_dir is not None else resolved_state.parent
    )
    norm_root = os.path.normcase(str(resolved_root))
    norm_state = os.path.normcase(str(resolved_state))
    digest = hashlib.sha256(f"{norm_root}\0{norm_state}".encode("utf-8")).hexdigest()[:24]
    meta_base = Path(lock_dir) if lock_dir is not None else (resolved_root / ".local" / "locks")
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
