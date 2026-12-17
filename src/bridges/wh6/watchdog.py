"""Lightweight background terminal watchdog for WH6Bridge."""

from __future__ import annotations

import threading
import time
from typing import Any, Callable

from bridges.wh6.guard import WH6SafetyError, verify_simulation_process
from bridges.wh6.recovery import RecoveryConfig, WH6RecoveryManager, is_china_futures_trading_time
from bridges.wh6.ui_tree import collect_dialogs


class WH6Watchdog:
    """Poll WH6 terminal health at a light interval and delegate recovery serially."""

    def __init__(
        self,
        *,
        recovery: WH6RecoveryManager,
        run_serialized: Callable[[Callable[[], str]], str],
        config: RecoveryConfig | None = None,
        verify_fn: Callable[[int | None], Any] = verify_simulation_process,
        collect_dialogs_fn: Callable[[int], list[Any]] | None = None,
    ) -> None:
        self.recovery = recovery
        self._run_serialized = run_serialized
        self.config = config or recovery.config
        self._verify = verify_fn
        self._collect_dialogs = collect_dialogs_fn or (
            lambda pid: collect_dialogs(pid, self.recovery.ui_map)
        )

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._op_lock = threading.Lock()
        self._op_name: str | None = None
        self._op_started_at: float | None = None

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def mark_operation_start(self, op_name: str) -> None:
        with self._op_lock:
            self._op_name = op_name
            self._op_started_at = time.monotonic()

    def mark_operation_end(self) -> None:
        with self._op_lock:
            self._op_name = None
            self._op_started_at = None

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

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None

    def probe_once(self) -> str:
        """Perform one lightweight check; invoke serialized recovery only when an anomaly exists."""
        if not self.config.enabled:
            return "DISABLED"
        if self.recovery.state.paused:
            return "PAUSED"

        with self._op_lock:
            if self._op_name is not None and self._op_started_at is not None:
                elapsed = time.monotonic() - self._op_started_at
                if elapsed > self.config.operation_timeout_seconds:
                    self.recovery.state.record_alert(
                        f"WH6 操作超时警告: {self._op_name} 已持续 {elapsed:.1f}s"
                    )

        try:
            proc = self._verify(self.recovery.pid)
        except WH6SafetyError:
            if self.config.non_trading_silent and not is_china_futures_trading_time():
                self.recovery.state.last_action = "IDLE_NON_TRADING"
                return "IDLE_NON_TRADING"
            return self._run_serialized(self.recovery.recover_step)

        dialogs = self._collect_dialogs(proc.pid)
        if dialogs:
            return self._run_serialized(self.recovery.recover_step)

        self.recovery.state.healthy = True
        return "HEALTHY"

    def _loop(self) -> None:
        while not self._stop_event.wait(timeout=self.config.check_interval_seconds):
            try:
                self.probe_once()
            except Exception as exc:  # pragma: no cover - defensive daemon guard
                self.recovery.state.record_alert(f"Watchdog 巡检异常: {exc}")
