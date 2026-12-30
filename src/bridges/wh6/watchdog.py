"""Lightweight background terminal watchdog for WH6Bridge."""

from __future__ import annotations

import inspect
import threading
import time
from typing import Any, Callable

from bridges.wh6.guard import WH6SafetyError, verify_simulation_process
from bridges.wh6.recovery import RecoveryConfig, TerminalPhase, WH6RecoveryManager, is_china_futures_trading_time
from bridges.wh6.ui_tree import PopupCategory, classify_popup, collect_dialogs

_POPUP_BLOCK_ACTIONS = frozenset(
    {
        "UNKNOWN_POPUP_OBSERVED",
        "UNEXPECTED_CONFIRM_OBSERVED",
        "SAFE_DISMISS_FAILED",
    }
)


class WH6Watchdog:
    """Poll WH6 terminal health at a light interval and delegate recovery serially."""

    def __init__(
        self,
        *,
        recovery: WH6RecoveryManager,
        run_serialized: Callable[..., str],
        config: RecoveryConfig | None = None,
        verify_fn: Callable[[int | None], Any] = verify_simulation_process,
        collect_dialogs_fn: Callable[[int], list[Any]] | None = None,
        on_operation_timeout: Callable[[str, float], str | None] | None = None,
        lock_acquire_timeout: float = 1.0,
    ) -> None:
        self.recovery = recovery
        self._run_serialized = run_serialized
        self.config = config or recovery.config
        self._verify = verify_fn
        self._collect_dialogs = collect_dialogs_fn or (lambda pid: collect_dialogs(pid, self.recovery.ui_map))
        self._on_operation_timeout = on_operation_timeout
        self._lock_acquire_timeout = lock_acquire_timeout

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._op_lock = threading.Lock()
        self._op_name: str | None = None
        self._op_category: str = "READ"
        self._op_started_at: float | None = None
        self._op_timed_out: bool = False
        try:
            sig = inspect.signature(run_serialized)
            self._run_serialized_accepts_timeout = "timeout" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
        except (TypeError, ValueError):
            self._run_serialized_accepts_timeout = False

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def current_operation_category(self) -> str:
        with self._op_lock:
            return self._op_category

    def get_operation_state(self) -> dict[str, Any]:
        """Return a thread-safe snapshot of the active serialized UI operation."""
        with self._op_lock:
            return {
                "operation_in_progress": self._op_name is not None,
                "current_operation_category": self._op_category if self._op_name is not None else "",
                "operation_timed_out": bool(self._op_timed_out),
            }

    @staticmethod
    def _infer_op_category(op_name: str) -> str:
        name = (op_name or "").strip().lower()
        if name.startswith(("get_", "read_", "check_", "probe_", "inspect_")):
            return "READ"
        if name.startswith(("sync_watchlist", "watchlist")):
            return "WRITE_PRE_SEND"
        if name.startswith(("submit_order", "cancel_order")):
            return "WRITE_SEND"
        return "READ"

    def mark_operation_start(self, op_name: str, *, category: str | None = None) -> None:
        resolved = category or self._infer_op_category(op_name)
        with self._op_lock:
            self._op_name = op_name
            self._op_category = resolved
            self._op_started_at = time.monotonic()
            self._op_timed_out = False

    def mark_operation_stage(self, category: str) -> None:
        """Update active operation stage (e.g. WRITE_PRE_SEND -> WRITE_SEND at send boundary)."""
        with self._op_lock:
            if self._op_name is not None:
                self._op_category = category

    def mark_operation_end(self) -> bool:
        with self._op_lock:
            was_timed_out = self._op_timed_out
            self._op_name = None
            self._op_category = "READ"
            self._op_started_at = None
            self._op_timed_out = False
            return was_timed_out

    def start(self) -> None:
        if not self.config.enabled or self.is_running:
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._loop,
            name="wh6-watchdog",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> bool:
        self._stop_event.set()
        if self._thread is None:
            return True
        self._thread.join(timeout=timeout)
        if self._thread.is_alive():
            # Preserve reference so is_running stays True and start() cannot spawn a second thread.
            return False
        self._thread = None
        return True

    def _invoke_serialized_recovery(self) -> str:
        try:
            if self._run_serialized_accepts_timeout:
                return self._run_serialized(
                    self.recovery.recover_step,
                    timeout=self._lock_acquire_timeout,
                )
            return self._run_serialized(self.recovery.recover_step)
        except TimeoutError:
            timed_out_op: tuple[str, float, str] | None = None
            with self._op_lock:
                if self._op_name is not None and self._op_started_at is not None:
                    elapsed = time.monotonic() - self._op_started_at
                    if elapsed > self.config.operation_timeout_seconds:
                        self._op_timed_out = True
                        timed_out_op = (self._op_name, elapsed, self._op_category)
            if timed_out_op is None:
                # Lock contention alone does NOT prove a hang; defer this probe cycle cleanly.
                self.recovery.state.last_action = "LOCK_BUSY_DEFERRED"
                return "LOCK_BUSY_DEFERRED"
            op_name, elapsed, op_category = timed_out_op
            msg = f"WH6 操作超时警告: {op_name} ({op_category}) 已持续 {elapsed:.1f}s (UI 锁竞争)"
            self.recovery.state.last_action = "OPERATION_TIMEOUT"
            self.recovery.state.last_error = msg
            self.recovery.state.record_alert(msg)
            if op_category == "READ":
                self.recovery.state.read_degraded = True
            else:
                self.recovery.state.healthy = False
            if self._on_operation_timeout is not None:
                res = self._on_operation_timeout(op_name, elapsed)
                if res:
                    return res
            return "OPERATION_TIMEOUT"

    def probe_once(self) -> str:
        """Perform one lightweight check; never short-circuit on generic paused flags."""
        if not self.config.enabled:
            return "DISABLED"

        timed_out_op: tuple[str, float, str] | None = None
        with self._op_lock:
            if self._op_name is not None and self._op_started_at is not None:
                elapsed = time.monotonic() - self._op_started_at
                if elapsed > self.config.operation_timeout_seconds:
                    self._op_timed_out = True
                    timed_out_op = (self._op_name, elapsed, self._op_category)
                else:
                    # Normal operation in progress within timeout budget; Executor owns its dialogs.
                    return "OP_IN_PROGRESS_SKIPPED"

        if timed_out_op is not None:
            op_name, elapsed, op_category = timed_out_op
            msg = f"WH6 操作超时警告: {op_name} ({op_category}) 已持续 {elapsed:.1f}s"
            self.recovery.state.last_action = "OPERATION_TIMEOUT"
            self.recovery.state.last_error = msg
            self.recovery.state.record_alert(msg)
            if op_category == "READ":
                self.recovery.state.read_degraded = True
            else:
                self.recovery.state.healthy = False
            if self._on_operation_timeout is not None:
                res = self._on_operation_timeout(op_name, elapsed)
                if res:
                    return res
            return "OPERATION_TIMEOUT"

        # If manual authentication / account identity resolution is required,
        # keep read-only health monitoring active so recovery resumes once resolved.
        # Benign SAFE_DISMISS dialogs are delegated to serialized recovery instead of pinning auth_blocked.
        if self.recovery.state.auth_blocked:
            try:
                proc = self._verify(self.recovery.pid)
                dialogs = self._collect_dialogs(proc.pid)
                if not dialogs:
                    self.recovery.clear_auth_blocker()
                    return self._invoke_serialized_recovery()
                rules = self.recovery.ui_map.popup_rules
                if all(classify_popup(d, rules).category == PopupCategory.SAFE_DISMISS for d in dialogs):
                    return self._invoke_serialized_recovery()
            except WH6SafetyError:
                pass
            return "MANUAL_AUTH_REQUIRED"

        try:
            proc = self._verify(self.recovery.pid)
        except WH6SafetyError:
            if self.recovery.state.launch_exhausted:
                self.recovery.state.healthy = False
                self.recovery.state.auto_recovering = False
                self.recovery.state.last_action = "LAUNCH_EXHAUSTED"
                return "LAUNCH_EXHAUSTED"
            if not self.recovery.auto_relaunch_enabled:
                if self.recovery.state.phase == TerminalPhase.DEGRADED_POPUP:
                    self.recovery.state.phase = TerminalPhase.IDLE_WAIT_START
                self.recovery.state.healthy = False
                self.recovery.state.auto_recovering = False
                self.recovery.state.last_action = "IDLE_WAIT_STRATEGY_START"
                return "IDLE_WAIT_STRATEGY_START"
            if self.config.non_trading_silent and not is_china_futures_trading_time(self.recovery._now()):
                if self.recovery.state.phase == TerminalPhase.DEGRADED_POPUP:
                    self.recovery.state.phase = TerminalPhase.DISCONNECTED
                self.recovery.state.last_action = "IDLE_NON_TRADING"
                return "IDLE_NON_TRADING"
            return self._invoke_serialized_recovery()

        # Read-only check for leftover '下单小窗口'; actual WM_CLOSE executes serially inside recover_step().
        has_stray = self.recovery.has_stray_order_windows(proc.pid)

        dialogs = self._collect_dialogs(proc.pid)
        if dialogs or has_stray:
            return self._invoke_serialized_recovery()

        if (
            self.recovery.state.auto_recovering
            or self.recovery.state.snapshot_pending
            or self.recovery.state.launch_exhausted
            or self.recovery.state.paused
            or self.recovery.state.phase == TerminalPhase.DEGRADED_POPUP
            or self.recovery.state.last_action in _POPUP_BLOCK_ACTIONS
        ):
            return self._invoke_serialized_recovery()

        self.recovery.state.healthy = True
        self.recovery.state.read_degraded = False
        return "HEALTHY"

    def _loop(self) -> None:
        while not self._stop_event.wait(timeout=self.config.check_interval_seconds):
            try:
                self.probe_once()
            except Exception as exc:  # pragma: no cover - defensive daemon guard
                self.recovery.state.record_alert(f"Watchdog 巡检异常: {exc}")
