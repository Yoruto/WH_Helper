"""Single-threaded STA RPA Actor with priority scheduling and poll coalescing for WH6."""

from __future__ import annotations

from concurrent.futures import Future, TimeoutError as FutureTimeoutError
from dataclasses import dataclass, field
from enum import IntEnum
import heapq
import logging
import threading
import time
from typing import Any, Callable, TypeVar

from contracts import BridgeError

_logger = logging.getLogger("wh_helper.wh6_rpa_actor")
_T = TypeVar("_T")


class UiPriority(IntEnum):
    """Strict execution priority for serialized WH6 desktop UI commands."""

    URGENT_CLOSE = 0
    CANCEL = 1
    RECONCILE_PROBE = 2
    OPEN = 3
    RECOVERY = 4
    LIGHT_POLL = 5


@dataclass(order=False)
class _UiTask:
    priority: int
    seq: int
    op_name: str
    category: str
    fn: Callable[[], Any]
    future: Future[Any]
    coalesce_key: str | None = None
    deadline_mono: float | None = None
    cancelled: bool = False
    started: bool = False
    on_start: Callable[[str, str], None] | None = None
    on_end: Callable[[], Any] | None = None
    raise_bridge_error: bool = True
    created_mono: float = field(default_factory=time.monotonic)


class WH6UiActor:
    """Dedicated single-threaded STA COM worker owning all serialized WH6 Win32/UIA operations.

    Features:
    - Strict priority queue (`URGENT_CLOSE > CANCEL > RECONCILE_PROBE > OPEN > RECOVERY > LIGHT_POLL`).
    - Coalescing of duplicate queued light polls (`coalesce_key`) so background refreshes never pile up.
    - Re-entrant inline execution when already running on the actor thread.
    - Bounded caller timeouts (`wait_timeout`) with automatic stale-task cancellation before execution.
    - Respects the external `ui_lock` (`WH6_UI_LOCK`) for compatibility with legacy callers/tests.
    """

    def __init__(
        self,
        *,
        ui_lock: threading.Lock,
        default_timeout: float = 5.0,
        thread_name: str = "wh6-rpa-actor",
    ) -> None:
        self._ui_lock = ui_lock
        self._default_timeout = max(0.2, float(default_timeout))
        self._thread_name = thread_name

        self._cond = threading.Condition()
        self._heap: list[tuple[int, int, _UiTask]] = []
        self._queued_by_key: dict[str, _UiTask] = {}
        self._seq: int = 0
        self._stop_requested: bool = False
        self._thread: threading.Thread | None = None
        self._thread_ident: int | None = None
        self._running_op: str | None = None
        self._coalesced_count: int = 0
        self._executed_count: int = 0
        self._timeout_count: int = 0

    def _ensure_started_locked(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_requested = False
        th = threading.Thread(target=self._run_loop, name=self._thread_name, daemon=True)
        self._thread = th
        th.start()

    def stats(self) -> dict[str, Any]:
        with self._cond:
            pending = sum(1 for _, _, t in self._heap if not t.cancelled)
            return {
                "alive": bool(self._thread is not None and self._thread.is_alive()),
                "queue_depth": pending,
                "running_op": self._running_op,
                "executed_count": self._executed_count,
                "coalesced_count": self._coalesced_count,
                "timeout_count": self._timeout_count,
            }

    def execute(
        self,
        priority: UiPriority,
        op_name: str,
        fn: Callable[[], _T],
        *,
        category: str = "READ",
        wait_timeout: float | None = None,
        queue_timeout: float | None = None,
        coalesce_key: str | None = None,
        on_start: Callable[[str, str], None] | None = None,
        on_end: Callable[[], Any] | None = None,
        raise_bridge_error: bool = True,
    ) -> _T:
        """Submit `fn` to the STA actor and wait up to `wait_timeout` seconds for its result."""
        timeout = self._default_timeout if wait_timeout is None else max(0.05, float(wait_timeout))
        q_timeout = timeout if queue_timeout is None else max(0.05, float(queue_timeout))

        # Re-entrant call from inside the STA worker thread itself executes inline immediately.
        if self._thread_ident is not None and threading.get_ident() == self._thread_ident:
            return fn()

        fut: Future[Any]
        task: _UiTask
        coalesced = False
        with self._cond:
            self._ensure_started_locked()
            existing = self._queued_by_key.get(coalesce_key) if coalesce_key else None
            if existing is not None and not existing.started and not existing.cancelled and not existing.future.done():
                # Coalesce duplicate light poll; upgrade priority if new caller is more urgent.
                if int(priority) < existing.priority:
                    existing.priority = int(priority)
                    heapq.heappush(self._heap, (existing.priority, existing.seq, existing))
                self._coalesced_count += 1
                fut = existing.future
                task = existing
                coalesced = True
            else:
                self._seq += 1
                fut = Future()
                task = _UiTask(
                    priority=int(priority),
                    seq=self._seq,
                    op_name=op_name,
                    category=category,
                    fn=fn,
                    future=fut,
                    coalesce_key=coalesce_key,
                    deadline_mono=time.monotonic() + q_timeout,
                    on_start=on_start,
                    on_end=on_end,
                    raise_bridge_error=raise_bridge_error,
                )
                if coalesce_key:
                    self._queued_by_key[coalesce_key] = task
                heapq.heappush(self._heap, (task.priority, task.seq, task))
                self._cond.notify()

        try:
            return fut.result(timeout=timeout)
        except FutureTimeoutError as exc:
            was_started = False
            with self._cond:
                self._timeout_count += 1
                was_started = task.started
                if not coalesced and not task.started:
                    task.cancelled = True
                    if task.coalesce_key and self._queued_by_key.get(task.coalesce_key) is task:
                        self._queued_by_key.pop(task.coalesce_key, None)
            msg = f"WH6 界面繁忙 ({op_name} 等待超时 >{timeout:.1f}s)，稍后将自动重试"
            if raise_bridge_error:
                maybe_sent = was_started and category != "READ"
                code = "E_WH6_SEND_UNCERTAIN" if maybe_sent else "E_WH6_LOCK_TIMEOUT"
                raise BridgeError(msg, code=code, send_possible=maybe_sent) from exc
            raise TimeoutError(msg) from exc

    def stop(self, timeout: float = 2.0) -> bool:
        """Gracefully stop the STA actor thread and cancel any unstarted queued commands."""
        with self._cond:
            th = self._thread
            if th is None or not th.is_alive():
                self._thread = None
                self._thread_ident = None
                return True
            self._stop_requested = True
            for _, _, task in self._heap:
                if not task.started and not task.future.done():
                    task.cancelled = True
                    task.future.set_exception(
                        BridgeError("WH6 RPA Actor 已停止", code="E_WH6_LOCK_TIMEOUT", send_possible=False)
                    )
            self._heap.clear()
            self._queued_by_key.clear()
            self._cond.notify_all()

        if threading.get_ident() == th.ident:
            return True
        th.join(timeout=max(0.1, float(timeout)))
        with self._cond:
            if th.is_alive():
                return False
            self._thread = None
            self._thread_ident = None
            return True

    def _init_com_sta(self) -> None:
        try:
            import comtypes

            comtypes.CoInitializeEx(comtypes.COINIT_APARTMENTTHREADED)
        except Exception:
            pass

    def _uninit_com_sta(self) -> None:
        try:
            import comtypes

            comtypes.CoUninitialize()
        except Exception:
            pass

    def _run_loop(self) -> None:
        self._thread_ident = threading.get_ident()
        self._init_com_sta()
        try:
            while True:
                task: _UiTask | None = None
                with self._cond:
                    while not self._heap and not self._stop_requested:
                        self._cond.wait(timeout=0.5)
                    if self._stop_requested and not self._heap:
                        return
                    while self._heap:
                        prio, _seq, cand = heapq.heappop(self._heap)
                        if cand.cancelled or cand.started or cand.future.done():
                            continue
                        # Skip stale heap duplicates left from priority upgrade.
                        if prio != cand.priority:
                            continue
                        if cand.coalesce_key and self._queued_by_key.get(cand.coalesce_key) is cand:
                            self._queued_by_key.pop(cand.coalesce_key, None)
                        if cand.deadline_mono is not None and time.monotonic() > cand.deadline_mono:
                            cand.cancelled = True
                            if not cand.future.done():
                                msg = f"WH6 界面繁忙 ({cand.op_name} 排队超时)，稍后将自动重试"
                                exc: BaseException = (
                                    BridgeError(msg, code="E_WH6_LOCK_TIMEOUT", send_possible=False)
                                    if cand.raise_bridge_error
                                    else TimeoutError(msg)
                                )
                                cand.future.set_exception(exc)
                            continue
                        task = cand
                        self._running_op = cand.op_name
                        break
                if task is None:
                    continue
                self._execute_task(task)
                with self._cond:
                    self._running_op = None
                    self._executed_count += 1
        finally:
            with self._cond:
                self._running_op = None
                self._thread_ident = None
            self._uninit_com_sta()

    def _execute_task(self, task: _UiTask) -> None:
        lock_wait = self._default_timeout
        if task.deadline_mono is not None:
            remaining = task.deadline_mono - time.monotonic()
            lock_wait = max(0.05, min(lock_wait, remaining))
        acquired = self._ui_lock.acquire(timeout=lock_wait)
        if not acquired:
            if not task.future.done():
                msg = f"WH6 界面繁忙 ({task.op_name} 等待锁超时)，稍后将自动重试"
                exc: BaseException = (
                    BridgeError(msg, code="E_WH6_LOCK_TIMEOUT", send_possible=False)
                    if task.raise_bridge_error
                    else TimeoutError(msg)
                )
                task.future.set_exception(exc)
            return
        try:
            with self._cond:
                if (
                    task.cancelled
                    or task.future.done()
                    or (task.deadline_mono is not None and time.monotonic() > task.deadline_mono)
                ):
                    task.cancelled = True
                    if not task.future.done():
                        msg = f"WH6 界面繁忙 ({task.op_name} 等待锁超时)，稍后将自动重试"
                        exc_exp: BaseException = (
                            BridgeError(msg, code="E_WH6_LOCK_TIMEOUT", send_possible=False)
                            if task.raise_bridge_error
                            else TimeoutError(msg)
                        )
                        task.future.set_exception(exc_exp)
                    return
                task.started = True
            if task.on_start is not None:
                try:
                    task.on_start(task.op_name, task.category)
                except Exception:
                    pass
            try:
                res = task.fn()
            except BaseException as exc:
                if not task.future.done():
                    task.future.set_exception(exc)
            else:
                if not task.future.done():
                    task.future.set_result(res)
            finally:
                if task.on_end is not None:
                    try:
                        task.on_end()
                    except Exception:
                        pass
        finally:
            self._ui_lock.release()
