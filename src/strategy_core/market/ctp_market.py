"""Read-only CTP MdApi client abstraction, bounded mailbox, and isolated subprocess host.

Architecture boundary (approved read-only exception):
- Only MdApi market-data subscription is permitted; never creates TraderApi,
  never touches the temporary execution Journal, and has no trading control
  pipe access.
- When disabled, never imports any CTP DLL or starts a worker subprocess.
- Default isolation runs the native CTP MdApi receiver in a dedicated read-only
  child process communicating over bounded newline-delimited JSON IPC.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
import importlib.util
import json
import logging
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Iterable, Protocol

from strategy_core.market.market_data import (
    CtpFeedConfig,
    MarketQuoteSnapshot,
    normalize_ctp_depth,
)


_LOGGER = logging.getLogger(__name__)
_CREDENTIAL_REDACT_RE = re.compile(
    r"(?i)(password|passwd|auth_?code|app_?id|user_?id|investor_?id|secret|token)\s*[:=]\s*[^\s,;\"'}]+"
)


def _sanitize_stderr_line(line: str, *, max_len: int = 240) -> str:
    cleaned = _CREDENTIAL_REDACT_RE.sub(lambda m: f"{m.group(1)}=<REDACTED>", line.strip())
    if len(cleaned) > max_len:
        return cleaned[:max_len] + "..."
    return cleaned


_IPC_PROTOCOL_VERSION = "CTP_MD_WORKER/1"
_MAX_IPC_LINE_BYTES = 16_384
_NON_RETRYABLE_SUB_ERROR_MARKERS = (
    "不存在",
    "无效合约",
    "非法合约",
    "找不到合约",
    "合约已退市",
    "not exist",
    "not found",
    "invalid instrument",
    "unknown instrument",
)


def _parse_sub_failed_reason(reason: Any) -> tuple[int, str | None, str] | None:
    """Parse ``CTP_MD_SUB_FAILED:<err_id>:[<inst_id>:]<msg>`` emitted by ctp_worker."""
    text = str(reason or "").strip()
    if not text.startswith("CTP_MD_SUB_FAILED:"):
        return None
    parts = text.split(":", 3)
    if len(parts) < 3:
        return None
    try:
        error_id = int(parts[1])
    except ValueError:
        return None
    if len(parts) == 4:
        inst_id = parts[2].strip() or None
        err_msg = parts[3].strip()
    else:
        inst_id = None
        err_msg = parts[2].strip()
    return error_id, inst_id, err_msg


def _is_non_retryable_sub_error(err_msg: str) -> bool:
    """Return True when subscription error clearly points to an invalid/unknown instrument."""
    lowered = (err_msg or "").lower()
    return any(marker in lowered for marker in _NON_RETRYABLE_SUB_ERROR_MARKERS)


_KNOWN_CTP_MD_MODULES = ("openctp_ctp", "ctp_md", "ctp")

SOURCE_STATES = frozenset(
    {
        "INIT",
        "CONNECTING",
        "LOGGING_IN",
        "SUBSCRIBING",
        "WAITING_FIRST_QUOTE",
        "READY",
        "DEGRADED",
        "RECONNECTING",
        "DISCONNECTED",
        "STOPPED",
    }
)


@dataclass(frozen=True)
class CtpBindingProbe:
    """P0 dependency capability report for native CTP MdApi bindings."""

    available: bool
    module_name: str | None
    python_version: str
    reason_code: str


def probe_ctp_md_binding() -> CtpBindingProbe:
    """Check whether a supported read-only CTP MdApi binding is importable.

    Does not import legacy vnpy/V7/DSV runtimes and never loads DLLs during
    discovery (uses ``importlib.util.find_spec`` only).
    """
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    for name in _KNOWN_CTP_MD_MODULES:
        try:
            spec = importlib.util.find_spec(name)
        except (ImportError, ValueError):
            spec = None
        if spec is not None:
            return CtpBindingProbe(
                available=True,
                module_name=name,
                python_version=py_ver,
                reason_code="OK",
            )
    return CtpBindingProbe(
        available=False,
        module_name=None,
        python_version=py_ver,
        reason_code="CTP_BINDING_UNAVAILABLE",
    )


class LatestSlotMailbox:
    """Bounded per-contract latest-slot mailbox with coalescing & overflow counters.

    Thread-safe, non-blocking for both callback producers and the Owner consumer.
    """

    def __init__(self, *, max_contracts: int = 256) -> None:
        self._lock = threading.Lock()
        self._max_contracts = max(1, int(max_contracts))
        self._slots: dict[str, MarketQuoteSnapshot] = {}
        self._coalesced_by_contract: dict[str, int] = {}
        self.received_count: int = 0
        self.coalesced_count: int = 0
        self.dropped_overflow_count: int = 0

    def publish(self, snapshot: MarketQuoteSnapshot) -> None:
        with self._lock:
            self.received_count += 1
            contract_id = snapshot.contract_id
            if contract_id in self._slots:
                self.coalesced_count += 1
                self._coalesced_by_contract[contract_id] = self._coalesced_by_contract.get(contract_id, 0) + 1
                self._slots[contract_id] = snapshot
                return
            if len(self._slots) >= self._max_contracts:
                self.dropped_overflow_count += 1
                return
            self._slots[contract_id] = snapshot

    def drain(self, *, max_items: int = 64) -> list[MarketQuoteSnapshot]:
        with self._lock:
            if not self._slots:
                return []
            items: list[MarketQuoteSnapshot] = []
            for key in list(self._slots.keys())[: max(1, int(max_items))]:
                items.append(self._slots.pop(key))
            return items

    def coalesced_for(self, contract_id: str) -> int:
        with self._lock:
            return self._coalesced_by_contract.get(contract_id, 0)

    def retain_contracts(self, contracts: Iterable[str]) -> None:
        keep = {str(c) for c in contracts}
        with self._lock:
            for key in list(self._slots):
                if key not in keep:
                    self._slots.pop(key, None)
            for key in list(self._coalesced_by_contract):
                if key not in keep:
                    self._coalesced_by_contract.pop(key, None)

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "pending_slots": len(self._slots),
                "received_count": self.received_count,
                "coalesced_count": self.coalesced_count,
                "dropped_overflow_count": self.dropped_overflow_count,
            }


class ReadOnlyMarketFeedClient(Protocol):
    """Non-blocking interface consumed on the Owner thread."""

    def start(self, contracts: Iterable[str]) -> None: ...

    def update_subscriptions(self, contracts: Iterable[str]) -> None: ...

    def poll_supervision(self, now_mono_ns: int | None = None) -> None:
        del now_mono_ns

    def drain_snapshots(self, *, max_items: int = 64) -> list[MarketQuoteSnapshot]: ...

    def status(self) -> dict[str, Any]: ...

    def close(self, *, timeout_seconds: float = 2.0) -> None: ...


class InMemoryAuxMarketFeedClient:
    """Injectable pure-Python auxiliary feed client for P1/P2 offline replay & fault tests."""

    def __init__(self, *, source: str = "CTP", source_instance: str = "ctp-injected", max_contracts: int = 256) -> None:
        self.source = source
        self.source_instance = source_instance
        self._mailbox = LatestSlotMailbox(max_contracts=max_contracts)
        self._state = "INIT"
        self._reason: str | None = None
        self._epoch = 1
        self._recv_seq = 0
        self._contracts: set[str] = set()

    def start(self, contracts: Iterable[str]) -> None:
        self._contracts = {str(c) for c in contracts}
        self._state = "WAITING_FIRST_QUOTE"
        self._reason = None

    def update_subscriptions(self, contracts: Iterable[str]) -> None:
        new_set = {str(c) for c in contracts}
        self._contracts = new_set
        self._mailbox.retain_contracts(new_set)

    def set_state(self, state: str, *, reason: str | None = None, bump_epoch: bool = False) -> None:
        if state not in SOURCE_STATES:
            raise ValueError(f"Unknown source state: {state!r}")
        if bump_epoch:
            self._epoch += 1
        self._state = state
        self._reason = reason

    def inject_snapshot(self, snapshot: MarketQuoteSnapshot) -> None:
        if self._state == "STOPPED":
            return
        if self._contracts and snapshot.contract_id not in self._contracts:
            return
        if self._state == "WAITING_FIRST_QUOTE" and snapshot.quality == "VALID":
            self._state = "READY"
        self._mailbox.publish(snapshot)

    def inject_ctp_raw(
        self,
        contract_id: str,
        raw_depth: dict[str, Any],
        *,
        tick_size: str | None = None,
        trading_day: str | None = None,
        session_id: str | None = None,
        source_time_utc: str | None = None,
        received_mono_ns: int | None = None,
    ) -> MarketQuoteSnapshot:
        self._recv_seq += 1
        snap = normalize_ctp_depth(
            raw_depth,
            contract_id=contract_id,
            source_epoch=self._epoch,
            recv_seq=self._recv_seq,
            received_mono_ns=time.monotonic_ns() if received_mono_ns is None else int(received_mono_ns),
            tick_size=tick_size,
            trading_day=trading_day,
            session_id=session_id,
            source_time_utc=source_time_utc,
            source_instance=self.source_instance,
        )
        self.inject_snapshot(snap)
        return snap

    def poll_supervision(self, now_mono_ns: int | None = None) -> None:
        del now_mono_ns

    def drain_snapshots(self, *, max_items: int = 64) -> list[MarketQuoteSnapshot]:
        return self._mailbox.drain(max_items=max_items)

    def coalesced_for(self, contract_id: str) -> int:
        return self._mailbox.coalesced_for(contract_id)

    def status(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "source_instance": self.source_instance,
            "isolation_mode": "IN_MEMORY",
            "state": self._state,
            "reason": self._reason,
            "source_epoch": self._epoch,
            "reconnect_attempts": 0,
            "subscribed_contracts": sorted(self._contracts),
            "mailbox": self._mailbox.stats(),
        }

    def close(self, *, timeout_seconds: float = 2.0) -> None:
        self._state = "STOPPED"
        self._reason = "CLOSED"


def _prefer_console_python(executable: str) -> str:
    """Prefer sibling ``python.exe`` over ``pythonw.exe`` for reliable stdin/stdout/stderr pipes."""
    exe_path = Path(executable)
    if exe_path.name.lower() == "pythonw.exe":
        sibling = exe_path.with_name("python.exe")
        if sibling.is_file():
            return str(sibling)
    return executable


def resolve_ctp_worker_command(python_executable: str | None = None) -> list[str]:
    """Build the read-only CTP worker launch command for source, green, and frozen EXE builds."""
    if python_executable is not None:
        return [_prefer_console_python(python_executable), "-X", "utf8", "-m", "strategy_core.market.ctp_worker"]
    if getattr(sys, "frozen", False):
        exe = Path(sys.executable).resolve()
        return [str(exe), "--ctp-worker"]
    return [_prefer_console_python(sys.executable), "-X", "utf8", "-m", "strategy_core.market.ctp_worker"]


def _is_sub_failure_reason(reason: str | None) -> bool:
    return isinstance(reason, str) and reason.startswith(("CTP_MD_SUB_FAILED:", "CTP_MD_SUB_INVALID_CONTRACT:"))


@dataclass
class _WorkerHandle:
    """Detached resources belonging to one worker generation for lock-free reaping."""

    epoch: int
    proc: subprocess.Popen[str] | None
    ctrl_queue: queue.Queue[dict[str, Any] | None] | None
    writer_thread: threading.Thread | None
    reader_thread: threading.Thread | None
    stderr_thread: threading.Thread | None


def _signal_queue_shutdown(
    ctrl_queue: queue.Queue[dict[str, Any] | None],
    *,
    stop_payload: dict[str, Any] | None = None,
) -> None:
    """Drain queued control messages and guarantee a None sentinel reaches the writer thread."""
    while True:
        try:
            ctrl_queue.get_nowait()
        except queue.Empty:
            break
    if stop_payload is not None:
        try:
            ctrl_queue.put_nowait(stop_payload)
        except queue.Full:
            pass
    try:
        ctrl_queue.put_nowait(None)
    except queue.Full:
        try:
            ctrl_queue.get_nowait()
        except queue.Empty:
            pass
        try:
            ctrl_queue.put_nowait(None)
        except queue.Full:
            pass


class SubprocessCtpMarketClient:
    """Isolated read-only subprocess host for native CTP MdApi reception.

    The child process has no trading control pipe access and no Journal access.
    All stdin/stdout I/O runs on dedicated daemon threads writing to bounded
    queues/mailboxes; the Owner thread never blocks on subprocess calls.
    """

    def __init__(
        self,
        config: CtpFeedConfig,
        *,
        boot_id: str,
        python_executable: str | None = None,
        worker_command_override: list[str] | None = None,
        worker_env_override: dict[str, str] | None = None,
        fallback_front_urls: Iterable[str] = (),
        connect_timeout_seconds: float = 15.0,
        clock_mono_ns: Callable[[], int] = time.monotonic_ns,
    ) -> None:
        self.config = config
        self.boot_id = str(boot_id)
        self._python_override = python_executable
        self._command_override = list(worker_command_override) if worker_command_override else None
        self._env_override = dict(worker_env_override) if worker_env_override is not None else None
        self._clock_mono_ns = clock_mono_ns
        front_candidates: list[str] = []
        for raw_url in (config.front_url, *fallback_front_urls):
            clean = str(raw_url or "").strip()
            if clean and clean not in front_candidates:
                front_candidates.append(clean)
        self._front_urls: list[str] = front_candidates or ([config.front_url] if config.front_url else [])
        self._current_front_index: int = 0
        self._connect_timeout_seconds: float = max(0.0, float(connect_timeout_seconds))
        self._connect_started_mono_ns: int = 0
        self._mailbox = LatestSlotMailbox(max_contracts=min(512, max(64, config.max_queue_size)))
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._ctrl_queue: queue.Queue[dict[str, Any] | None] | None = None
        self._writer_thread: threading.Thread | None = None
        self._reader_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._stderr_tail: deque[str] = deque(maxlen=20)
        self._state = "INIT"
        self._reason: str | None = None
        self._worker_epoch = 0
        self._recv_seq = 0
        self._contracts: set[str] = set()
        self._dropped_ipc_lines = 0
        self._dropped_control_items = 0
        self._reconnect_attempts = 0
        self._next_reconnect_mono_ns: int | None = None
        self._sub_retry_attempts = 0
        self._next_sub_retry_mono_ns: int | None = None
        self._failed_sub_insts: set[str] = set()
        self._invalid_sub_insts: set[str] = set()
        self._batch_unconfirmed_insts: set[str] = set()
        self._batch_sub_failed = False
        self._received_valid_quote = False
        self._last_worker_activity_mono_ns: int = 0
        self._worker_heartbeat_seen: bool = False
        self._liveness_timeout_seconds: float = 45.0
        self._stopped = False

    @staticmethod
    def _reap_worker(
        handle: _WorkerHandle | None,
        *,
        timeout_seconds: float = 0.5,
        graceful: bool = True,
    ) -> None:
        """Terminate and reap a detached worker generation outside self._lock."""
        if handle is None:
            return
        deadline = time.monotonic() + max(0.05, float(timeout_seconds))
        proc = handle.proc
        if proc is not None:
            if proc.poll() is None:
                if graceful:
                    grace = min(0.2, max(0.03, (deadline - time.monotonic()) * 0.4))
                    try:
                        proc.wait(timeout=grace)
                    except subprocess.TimeoutExpired:
                        pass
                if proc.poll() is None:
                    try:
                        proc.terminate()
                    except OSError:
                        pass
                    term_wait = min(0.15, max(0.03, (deadline - time.monotonic()) * 0.4))
                    try:
                        proc.wait(timeout=term_wait)
                    except subprocess.TimeoutExpired:
                        pass
                if proc.poll() is None:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    rem = max(0.05, deadline - time.monotonic())
                    try:
                        proc.wait(timeout=rem)
                    except subprocess.TimeoutExpired:
                        pass
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass

        cur = threading.current_thread()
        writer = handle.writer_thread
        if writer is not None and writer is not cur and writer.is_alive():
            writer.join(timeout=max(0.05, min(0.25, deadline - time.monotonic())))
            if writer.is_alive() and proc is not None and proc.stdin is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
                writer.join(timeout=0.1)
        for thread in (handle.reader_thread, handle.stderr_thread):
            if thread is not None and thread is not cur and thread.is_alive():
                thread.join(timeout=max(0.05, min(0.2, deadline - time.monotonic())))

    def _detach_worker_locked(self, *, send_stop: bool) -> _WorkerHandle | None:
        proc = self._proc
        ctrl_queue = self._ctrl_queue
        writer = self._writer_thread
        reader = self._reader_thread
        stderr = self._stderr_thread
        epoch = self._worker_epoch
        self._proc = None
        self._ctrl_queue = None
        self._writer_thread = None
        self._reader_thread = None
        self._stderr_thread = None
        if proc is None and ctrl_queue is None and writer is None and reader is None and stderr is None:
            return None
        if ctrl_queue is not None:
            stop_payload = (
                {
                    "protocol": _IPC_PROTOCOL_VERSION,
                    "kind": "STOP",
                    "boot_id": self.boot_id,
                    "worker_epoch": epoch,
                }
                if send_stop and proc is not None and proc.poll() is None
                else None
            )
            _signal_queue_shutdown(ctrl_queue, stop_payload=stop_payload)
        return _WorkerHandle(
            epoch=epoch,
            proc=proc,
            ctrl_queue=ctrl_queue,
            writer_thread=writer,
            reader_thread=reader,
            stderr_thread=stderr,
        )

    def _reset_sub_failure_locked(self) -> None:
        self._next_sub_retry_mono_ns = None
        self._sub_retry_attempts = 0
        self._failed_sub_insts.clear()
        self._invalid_sub_insts.clear()
        self._batch_unconfirmed_insts.clear()
        self._batch_sub_failed = False

    def _clear_sub_failure_for_inst_locked(self, bare_inst: str) -> None:
        if not bare_inst:
            return
        self._failed_sub_insts.discard(bare_inst)
        self._invalid_sub_insts.discard(bare_inst)
        self._batch_unconfirmed_insts.discard(bare_inst)
        if not self._failed_sub_insts and not self._batch_unconfirmed_insts:
            self._batch_sub_failed = False
            self._sub_retry_attempts = 0
            self._next_sub_retry_mono_ns = None
            if not self._invalid_sub_insts and self._state == "DEGRADED" and _is_sub_failure_reason(self._reason):
                self._state = "READY"
                self._reason = None

    def start(self, contracts: Iterable[str]) -> None:
        old_handle: _WorkerHandle | None = None
        with self._lock:
            self._contracts = {str(c) for c in contracts}
            if self._stopped or not self.config.enabled:
                self._state = "STOPPED"
                return
            if self._command_override is None:
                probe = probe_ctp_md_binding()
                if not probe.available:
                    self._state = "DEGRADED"
                    self._reason = probe.reason_code
                    return
            self._reconnect_attempts = 0
            self._next_reconnect_mono_ns = None
            old_handle = self._spawn_worker_locked()
        self._reap_worker(old_handle, timeout_seconds=0.5, graceful=False)

    def _active_front_url_locked(self) -> str:
        if self._front_urls:
            idx = self._current_front_index % len(self._front_urls)
            return self._front_urls[idx]
        return self.config.front_url

    def _advance_front_locked(self) -> tuple[str, str]:
        old_front = self._active_front_url_locked()
        if len(self._front_urls) > 1:
            self._current_front_index = (self._current_front_index + 1) % len(self._front_urls)
            new_front = self._front_urls[self._current_front_index]
            self.config = replace(self.config, front_url=new_front)
            return old_front, new_front
        return old_front, old_front

    def _spawn_worker_locked(self) -> _WorkerHandle | None:
        old_handle = self._detach_worker_locked(send_stop=False)
        cmd = (
            list(self._command_override)
            if self._command_override is not None
            else resolve_ctp_worker_command(self._python_override)
        )
        now_ns = self._clock_mono_ns()
        self._worker_epoch += 1
        self._state = "CONNECTING"
        self._last_worker_activity_mono_ns = now_ns
        self._connect_started_mono_ns = now_ns
        self._worker_heartbeat_seen = False
        self._reason = None
        self._received_valid_quote = False
        self._reset_sub_failure_locked()
        self._stderr_tail.clear()
        try:
            popen_kwargs: dict[str, Any] = {
                "stdin": subprocess.PIPE,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "bufsize": 1,
            }
            if self._env_override is not None:
                popen_kwargs["env"] = dict(self._env_override)
            elif getattr(sys, "frozen", False):
                popen_kwargs["env"] = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")
            if os.name == "nt":
                popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            proc = subprocess.Popen(cmd, **popen_kwargs)
        except OSError as exc:
            self._proc = None
            self._ctrl_queue = None
            self._schedule_reconnect_locked(f"WORKER_SPAWN_FAILED:{type(exc).__name__}")
            return old_handle
        epoch = self._worker_epoch
        ctrl_queue: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=16)
        self._proc = proc
        self._ctrl_queue = ctrl_queue
        self._enqueue_control_locked(
            {
                "protocol": _IPC_PROTOCOL_VERSION,
                "kind": "INIT",
                "boot_id": self.boot_id,
                "worker_epoch": epoch,
                "front_profile_id": self.config.front_profile_id,
                "front_url": self._active_front_url_locked(),
                "broker_id": self.config.broker_id,
                "contracts": sorted(self._contracts),
            }
        )
        self._writer_thread = threading.Thread(
            target=self._writer_loop,
            args=(proc, ctrl_queue, epoch),
            name=f"ctp-md-writer-{epoch}",
            daemon=True,
        )
        self._writer_thread.start()
        stderr_thread = threading.Thread(
            target=self._stderr_loop,
            args=(proc, epoch),
            name=f"ctp-md-stderr-{epoch}",
            daemon=True,
        )
        self._stderr_thread = stderr_thread
        stderr_thread.start()
        self._reader_thread = threading.Thread(
            target=self._reader_loop,
            args=(proc, epoch, stderr_thread),
            name=f"ctp-md-reader-{epoch}",
            daemon=True,
        )
        self._reader_thread.start()
        return old_handle

    def _stderr_loop(self, proc: subprocess.Popen[str], epoch: int) -> None:
        stream = proc.stderr
        if stream is None:
            return
        try:
            for raw_line in stream:
                sanitized = _sanitize_stderr_line(raw_line)
                if not sanitized:
                    continue
                with self._lock:
                    if epoch == self._worker_epoch:
                        self._stderr_tail.append(sanitized)
                _LOGGER.warning("[ctp-worker-%d stderr] %s", epoch, sanitized)
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except OSError:
                pass

    def update_subscriptions(self, contracts: Iterable[str]) -> None:
        with self._lock:
            new_set = {str(c) for c in contracts}
            if new_set == self._contracts:
                return
            self._contracts = new_set
            self._mailbox.retain_contracts(new_set)
            if self._failed_sub_insts or self._batch_unconfirmed_insts or self._batch_sub_failed:
                active_bare = {c.split(".")[-1].strip() for c in new_set if c.strip()}
                self._failed_sub_insts.intersection_update(active_bare)
                self._batch_unconfirmed_insts.intersection_update(active_bare)
                if not self._failed_sub_insts and not self._batch_unconfirmed_insts:
                    self._batch_sub_failed = False
                    self._next_sub_retry_mono_ns = None
                    self._sub_retry_attempts = 0
                    if self._state == "DEGRADED" and _is_sub_failure_reason(self._reason):
                        self._state = "READY" if self._received_valid_quote else "WAITING_FIRST_QUOTE"
                        self._reason = None
            if self._proc is not None and self._proc.poll() is None:
                self._enqueue_control_locked(
                    {
                        "protocol": _IPC_PROTOCOL_VERSION,
                        "kind": "SUBSCRIBE",
                        "boot_id": self.boot_id,
                        "worker_epoch": self._worker_epoch,
                        "contracts": sorted(self._contracts),
                    }
                )

    def _enqueue_control_locked(self, payload: dict[str, Any] | None) -> None:
        ctrl_queue = self._ctrl_queue
        if ctrl_queue is None:
            return
        try:
            ctrl_queue.put_nowait(payload)
            return
        except queue.Full:
            pass
        # Never block the Owner thread on a stuck worker pipe: shed stale SUBSCRIBE
        # requests so STOP or the latest SUBSCRIBE still fits immediately.
        retained: list[dict[str, Any] | None] = []
        dropped = False
        while True:
            try:
                existing = ctrl_queue.get_nowait()
            except queue.Empty:
                break
            if isinstance(existing, dict) and existing.get("kind") == "SUBSCRIBE":
                dropped = True
                self._dropped_control_items += 1
                continue
            retained.append(existing)
        if not dropped and retained and isinstance(payload, dict) and payload.get("kind") == "SUBSCRIBE":
            self._dropped_control_items += 1
            for item in retained:
                try:
                    ctrl_queue.put_nowait(item)
                except queue.Full:
                    break
            return
        if not dropped and payload is None and retained:
            retained = retained[1:]
            self._dropped_control_items += 1
        for item in retained:
            try:
                ctrl_queue.put_nowait(item)
            except queue.Full:
                break
        try:
            ctrl_queue.put_nowait(payload)
        except queue.Full:
            self._dropped_control_items += 1

    def _writer_loop(
        self,
        proc: subprocess.Popen[str],
        ctrl_queue: queue.Queue[dict[str, Any] | None],
        epoch: int,
    ) -> None:
        stdin = proc.stdin
        if stdin is None:
            return
        try:
            while True:
                item = ctrl_queue.get()
                if item is None:
                    break
                if proc.poll() is not None:
                    break
                stdin.write(json.dumps(item, separators=(",", ":")) + "\n")
                stdin.flush()
        except OSError:
            with self._lock:
                if epoch == self._worker_epoch and not self._stopped and self._state != "STOPPED":
                    self._schedule_reconnect_locked("WORKER_IPC_WRITE_FAILED")
        finally:
            try:
                stdin.close()
            except OSError:
                pass

    def _reader_loop(
        self,
        proc: subprocess.Popen[str],
        epoch: int,
        stderr_thread: threading.Thread | None = None,
    ) -> None:
        stdout = proc.stdout
        if stdout is None:
            return
        try:
            while True:
                line = stdout.readline(_MAX_IPC_LINE_BYTES + 1)
                if not line:
                    break
                if len(line) > _MAX_IPC_LINE_BYTES:
                    with self._lock:
                        self._dropped_ipc_lines += 1
                    while not line.endswith("\n"):
                        chunk = stdout.readline(_MAX_IPC_LINE_BYTES + 1)
                        if not chunk:
                            break
                        line = chunk
                    continue
                self._handle_worker_line(line, epoch)
        except Exception as exc:
            _LOGGER.warning("CTP read-only worker reader terminated: %s", exc)
        finally:
            try:
                stdout.close()
            except OSError:
                pass
            exit_code = proc.poll()
            if exit_code is None:
                try:
                    exit_code = proc.wait(timeout=0.1)
                except subprocess.TimeoutExpired:
                    exit_code = proc.poll()
            if stderr_thread is not None and stderr_thread.is_alive():
                stderr_thread.join(timeout=0.05)
            with self._lock:
                if (
                    epoch == self._worker_epoch
                    and not self._stopped
                    and self._state != "STOPPED"
                    and self._reason != "CTP_BINDING_UNAVAILABLE"
                ):
                    backoff = self.config.reconnect_backoff_seconds
                    delay_s = backoff[min(self._reconnect_attempts, len(backoff) - 1)]
                    self._reconnect_attempts += 1
                    self._state = "RECONNECTING"
                    last_err = self._stderr_tail[-1] if self._stderr_tail else ""
                    self._reason = f"WORKER_EXITED:{exit_code}:{last_err}" if last_err else f"WORKER_EXITED:{exit_code}"
                    self._next_reconnect_mono_ns = self._clock_mono_ns() + int(delay_s * 1_000_000_000)

    def _handle_worker_line(self, line: str, epoch: int) -> None:
        try:
            msg = json.loads(line)
        except ValueError:
            with self._lock:
                self._dropped_ipc_lines += 1
            return
        if not isinstance(msg, dict) or msg.get("protocol") != _IPC_PROTOCOL_VERSION:
            with self._lock:
                self._dropped_ipc_lines += 1
            return
        if msg.get("boot_id") != self.boot_id or msg.get("worker_epoch") != epoch:
            with self._lock:
                self._dropped_ipc_lines += 1
            return
        kind = msg.get("kind")
        if kind == "STATE":
            next_state = msg.get("state")
            next_reason = msg.get("reason")
            with self._lock:
                if epoch == self._worker_epoch and next_state in SOURCE_STATES:
                    self._last_worker_activity_mono_ns = self._clock_mono_ns()
                    self._state = next_state
                    self._reason = next_reason
                    if next_state in {"SUBSCRIBING", "WAITING_FIRST_QUOTE", "READY"}:
                        self._connect_started_mono_ns = 0
                    if next_state == "DEGRADED":
                        if isinstance(next_reason, str) and next_reason.startswith("CTP_MD_LOGIN_FAILED:"):
                            # Pre-open / transient login failure (e.g. ErrorID=7) keeps TCP up without
                            # firing OnFrontDisconnected; schedule bounded worker reconnect with backoff.
                            self._schedule_reconnect_locked(next_reason)
                            return
                        parsed = _parse_sub_failed_reason(next_reason)
                        if parsed is not None:
                            err_id, inst_id, err_msg = parsed
                            if _is_non_retryable_sub_error(err_msg):
                                if inst_id:
                                    self._invalid_sub_insts.add(inst_id)
                                    self._failed_sub_insts.discard(inst_id)
                                    self._batch_unconfirmed_insts.discard(inst_id)
                                else:
                                    self._batch_unconfirmed_insts.clear()
                                    self._batch_sub_failed = False
                                if not self._failed_sub_insts and not self._batch_unconfirmed_insts:
                                    self._next_sub_retry_mono_ns = None
                                detail = f"{inst_id}:{err_msg}" if inst_id else err_msg
                                self._reason = f"CTP_MD_SUB_INVALID_CONTRACT:{err_id}:{detail}"
                            else:
                                if inst_id:
                                    if inst_id not in self._invalid_sub_insts:
                                        self._failed_sub_insts.add(inst_id)
                                else:
                                    self._batch_sub_failed = True
                                    self._batch_unconfirmed_insts.update(
                                        c.split(".")[-1].strip()
                                        for c in self._contracts
                                        if c.strip() and c.split(".")[-1].strip() not in self._invalid_sub_insts
                                    )
                                if self._failed_sub_insts or self._batch_unconfirmed_insts:
                                    backoff = self.config.reconnect_backoff_seconds or (1.0,)
                                    delay_s = backoff[min(self._sub_retry_attempts, len(backoff) - 1)]
                                    self._sub_retry_attempts += 1
                                    self._next_sub_retry_mono_ns = self._clock_mono_ns() + int(delay_s * 1_000_000_000)
                    elif next_state in {"CONNECTING", "RECONNECTING", "STOPPED"}:
                        self._reset_sub_failure_locked()
            return
        if kind == "HEARTBEAT":
            with self._lock:
                if epoch == self._worker_epoch:
                    self._last_worker_activity_mono_ns = self._clock_mono_ns()
                    self._worker_heartbeat_seen = True
            return
        if kind == "SUB_ACK":
            inst_id = str(msg.get("instrument_id") or "").strip()
            if not inst_id:
                return
            with self._lock:
                if epoch == self._worker_epoch:
                    self._last_worker_activity_mono_ns = self._clock_mono_ns()
                    self._clear_sub_failure_for_inst_locked(inst_id)
            return
        if kind == "QUOTE":
            contract_id = msg.get("contract_id")
            raw = msg.get("raw")
            if not isinstance(contract_id, str) or not isinstance(raw, dict):
                return
            parent_mono_ns = self._clock_mono_ns()
            with self._lock:
                if epoch != self._worker_epoch or contract_id not in self._contracts:
                    return
                self._last_worker_activity_mono_ns = parent_mono_ns
                self._recv_seq += 1
                seq = self._recv_seq
            # Anchor received_mono_ns to the parent process monotonic clock so parent-side
            # queue latency (owner_consumed_mono_ns - received_mono_ns) shares one clock domain.
            first_obs_mono_ns = int(parent_mono_ns)
            snap = normalize_ctp_depth(
                raw,
                contract_id=contract_id,
                source_epoch=epoch,
                recv_seq=seq,
                received_mono_ns=first_obs_mono_ns,
                received_utc_ns=msg.get("received_utc_ns"),
                tick_size=msg.get("tick_size"),
                trading_day=msg.get("trading_day"),
                session_id=msg.get("session_id"),
                source_time_utc=msg.get("source_time_utc"),
                source_instance=str(msg.get("source_instance") or "ctp-md-subprocess"),
            )
            if snap.quality == "VALID":
                with self._lock:
                    if epoch == self._worker_epoch:
                        self._received_valid_quote = True
                        if self._state == "WAITING_FIRST_QUOTE" or (
                            self._state == "DEGRADED"
                            and isinstance(self._reason, str)
                            and self._reason.startswith("CTP_MD_RSP_ERROR:")
                        ):
                            self._state = "READY"
                            self._reason = None
                        self._reconnect_attempts = 0
                        bare_inst = contract_id.split(".")[-1].strip()
                        self._clear_sub_failure_for_inst_locked(bare_inst)
            self._mailbox.publish(snap)

    def _schedule_reconnect_locked(self, reason: str, *, rotate_front: bool = False) -> None:
        if rotate_front and len(self._front_urls) > 1:
            self._advance_front_locked()
        elif self._reconnect_attempts >= 2 and len(self._front_urls) > 1:
            self._advance_front_locked()
        backoff = self.config.reconnect_backoff_seconds or (1.0,)
        delay_s = backoff[min(self._reconnect_attempts, len(backoff) - 1)]
        self._reconnect_attempts += 1
        self._state = "RECONNECTING"
        self._reason = reason
        self._next_reconnect_mono_ns = self._clock_mono_ns() + int(delay_s * 1_000_000_000)

    def poll_supervision(self, now_mono_ns: int | None = None) -> None:
        now_ns = self._clock_mono_ns() if now_mono_ns is None else int(now_mono_ns)
        old_handle: _WorkerHandle | None = None
        with self._lock:
            if (
                not self._stopped
                and self._proc is not None
                and self._proc.poll() is None
                and self._state == "CONNECTING"
                and self._connect_timeout_seconds > 0
                and self._connect_started_mono_ns > 0
                and (now_ns - self._connect_started_mono_ns) >= int(self._connect_timeout_seconds * 1_000_000_000)
            ):
                old_front = self._active_front_url_locked()
                self._schedule_reconnect_locked(f"CTP_CONNECT_TIMEOUT:{old_front}", rotate_front=True)
                self._next_reconnect_mono_ns = None
                old_handle = self._spawn_worker_locked()
            elif (
                not self._stopped
                and self._worker_heartbeat_seen
                and self._proc is not None
                and self._proc.poll() is None
                and self._state not in {"STOPPED", "RECONNECTING"}
                and self._liveness_timeout_seconds > 0
                and self._last_worker_activity_mono_ns > 0
                and (now_ns - self._last_worker_activity_mono_ns) >= int(self._liveness_timeout_seconds * 1_000_000_000)
            ):
                self._schedule_reconnect_locked("CTP_WORKER_LIVENESS_TIMEOUT")
                self._next_reconnect_mono_ns = None
                old_handle = self._spawn_worker_locked()
            elif (
                not self._stopped
                and self._state == "RECONNECTING"
                and self._next_reconnect_mono_ns is not None
                and now_ns >= self._next_reconnect_mono_ns
            ):
                self._next_reconnect_mono_ns = None
                old_handle = self._spawn_worker_locked()
            elif (
                not self._stopped
                and self._state == "DEGRADED"
                and self._next_sub_retry_mono_ns is not None
                and now_ns >= self._next_sub_retry_mono_ns
                and self._proc is not None
                and self._proc.poll() is None
            ):
                self._next_sub_retry_mono_ns = None
                retry_contracts = sorted(
                    c for c in self._contracts if c.split(".")[-1].strip() not in self._invalid_sub_insts
                )
                if retry_contracts and (self._failed_sub_insts or self._batch_unconfirmed_insts):
                    self._enqueue_control_locked(
                        {
                            "protocol": _IPC_PROTOCOL_VERSION,
                            "kind": "SUBSCRIBE",
                            "boot_id": self.boot_id,
                            "worker_epoch": self._worker_epoch,
                            "contracts": retry_contracts,
                        }
                    )
                    backoff = self.config.reconnect_backoff_seconds or (1.0,)
                    delay_s = backoff[min(self._sub_retry_attempts, len(backoff) - 1)]
                    self._sub_retry_attempts += 1
                    self._next_sub_retry_mono_ns = now_ns + int(delay_s * 1_000_000_000)
        if old_handle is not None:
            self._reap_worker(old_handle, timeout_seconds=0.5, graceful=False)

    def drain_snapshots(self, *, max_items: int = 64) -> list[MarketQuoteSnapshot]:
        self.poll_supervision()
        return self._mailbox.drain(max_items=max_items)

    def coalesced_for(self, contract_id: str) -> int:
        return self._mailbox.coalesced_for(contract_id)

    def status(self) -> dict[str, Any]:
        with self._lock:
            alive = bool(self._proc is not None and self._proc.poll() is None)
            return {
                "source": "CTP",
                "source_instance": self.config.front_profile_id or "ctp-md-subprocess",
                "isolation_mode": self.config.isolation_mode,
                "state": self._state,
                "reason": self._reason,
                "source_epoch": self._worker_epoch,
                "worker_alive": alive,
                "reconnect_attempts": self._reconnect_attempts,
                "subscribed_contracts": sorted(self._contracts),
                "dropped_ipc_lines": self._dropped_ipc_lines,
                "last_stderr_tail": list(self._stderr_tail),
                "mailbox": self._mailbox.stats(),
            }

    def close(self, *, timeout_seconds: float = 1.0) -> None:
        with self._lock:
            self._stopped = True
            self._state = "STOPPED"
            self._reason = "CLOSED"
            self._next_reconnect_mono_ns = None
            self._reset_sub_failure_locked()
            handle = self._detach_worker_locked(send_stop=True)
        self._reap_worker(handle, timeout_seconds=timeout_seconds, graceful=True)

    def restart_worker(
        self,
        *,
        clear_flow_cache: bool = False,
        front_url: str | None = None,
    ) -> dict[str, Any]:
        """Restart the isolated read-only MdApi subprocess, optionally clearing flow cache or switching front."""
        with self._lock:
            if self._stopped or not self.config.enabled:
                return {
                    "ok": False,
                    "code": "E_CTP_RESTART_UNAVAILABLE",
                    "message": "行情客户端已停止或未启用",
                }
            if front_url and str(front_url).strip():
                clean_front = str(front_url).strip()
                if clean_front in self._front_urls:
                    self._current_front_index = self._front_urls.index(clean_front)
                else:
                    self._front_urls.insert(0, clean_front)
                    self._current_front_index = 0
                self.config = replace(self.config, front_url=clean_front)
            self._reconnect_attempts = 0
            self._next_reconnect_mono_ns = None
            old_handle = self._detach_worker_locked(send_stop=True)
        self._reap_worker(old_handle, timeout_seconds=1.0, graceful=True)

        cleared_dirs = cleanup_stale_ctp_flow_dirs() if clear_flow_cache else 0

        with self._lock:
            if self._stopped:
                return {
                    "ok": False,
                    "code": "E_CTP_RESTART_UNAVAILABLE",
                    "message": "行情客户端在重启期间已关闭",
                }
            stray_handle = self._spawn_worker_locked()
            epoch = self._worker_epoch
            active_front = self.config.front_url
        if stray_handle is not None:
            self._reap_worker(stray_handle, timeout_seconds=0.5, graceful=False)
        return {
            "ok": True,
            "front_url": active_front,
            "cleared_flow_dirs": cleared_dirs,
            "worker_epoch": epoch,
            "message": f"已重启只读 CTP 行情子进程 (epoch={epoch}, front={active_front}, 清理缓存={cleared_dirs})",
        }


def cleanup_stale_ctp_flow_dirs() -> int:
    """Best-effort cleanup of stale ``wh-ctp-md-*`` ASCII flow directories (never deletes active files)."""
    roots: list[Path] = []
    try:
        roots.append(Path(tempfile.gettempdir()))
    except Exception:
        pass
    if os.name == "nt":
        pub = os.environ.get("PUBLIC", r"C:\Users\Public").strip()
        if pub:
            roots.append(Path(pub) / "wh_ctp_flow")
        sys_root = os.environ.get("SystemRoot", r"C:\Windows").strip()
        if sys_root:
            roots.append(Path(sys_root) / "Temp" / "wh_ctp_flow")
    else:
        roots.append(Path("/tmp/wh_ctp_flow"))

    removed = 0
    seen: set[Path] = set()
    for root in roots:
        resolved = root.resolve(strict=False)
        if resolved in seen or not resolved.is_dir():
            continue
        seen.add(resolved)
        try:
            for child in resolved.iterdir():
                if not child.is_dir() or not child.name.startswith("wh-ctp-md-"):
                    continue
                try:
                    shutil.rmtree(child)
                    removed += 1
                except OSError:
                    pass
        except OSError:
            continue
    return removed
