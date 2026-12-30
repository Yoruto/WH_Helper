"""Engine & background worker lifecycle controller (calendar, QThread workers, safe shutdown)."""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import threading
import time
from typing import Any, Mapping

from PySide6.QtCore import QObject, QThread, QTimer, Signal

from contracts import (
    AccountSnapshot,
    BridgeError,
    MarketFeed,
    TradingBridge,
    resolve_app_path,
    resolve_bridge_state_path,
)
from strategy_core.runtime import MultiSymbolRunner, ReconcilePendingResult, reconcile_pending_orders_once
from strategy_core.scheduling import TradingCalendar, invalid_calendar_sentinel, load_trading_calendar
from strategy_core.state import StateStoreError, repair_persisted_state
from workbench.error_catalog import translate_exception
from workbench.services.account_service import AccountService
from workbench.services.models import ShutdownResult


class AccountRefreshWorker(QThread):
    """Fetch account snapshot and user account connection status off the Qt main thread."""

    snapshot_ready = Signal(object, object, object)
    refresh_failed = Signal(str, object, object)

    def __init__(self, bridge: TradingBridge, *, attempt_connect: bool = True) -> None:
        super().__init__()
        self._service = AccountService(bridge)
        self._attempt_connect = attempt_connect

    def run(self) -> None:
        outcome = self._service.fetch_snapshot(attempt_connect=self._attempt_connect)
        if outcome.skipped:
            return
        if outcome.ok and outcome.snapshot is not None:
            self.snapshot_ready.emit(outcome.snapshot, outcome.status, outcome.report)
        else:
            self.refresh_failed.emit(
                outcome.error or outcome.report.message,
                outcome.status,
                outcome.report,
            )


class EngineWorker(QThread):
    """Background worker driving MultiSymbolRunner."""

    tick_events = Signal(list)
    feed_status = Signal(dict)
    log_line = Signal(str)
    bridge_error = Signal(str)
    exited_unexpectedly = Signal(str, bool)
    stopped_cleanly = Signal()

    def __init__(
        self,
        config: Mapping[str, Any],
        *,
        bridge: TradingBridge,
        market_feed: MarketFeed | None = None,
        calendar: TradingCalendar | None = None,
        base_dir: Path | None = None,
    ) -> None:
        super().__init__()
        # Copy immutable snapshots so UI edits never race with the strategy thread.
        self.config = {
            **config,
            "symbols": [dict(s) for s in config.get("symbols", [])],
            "trade": dict(config.get("trade", {})),
        }
        self.bridge = bridge
        self.market_feed = market_feed
        self.calendar = calendar
        self.base_dir = base_dir
        self._stop_flag = False
        self._reconcile_requested = False
        self._runner_lock = threading.Lock()
        self._runner: MultiSymbolRunner | None = None
        self._staged_trade: dict[str, Any] | None = None
        self._repair_lock = threading.Lock()
        self._pending_repair: tuple[dict[str, Any], threading.Event, dict[str, Any]] | None = None

    def request_stop(self) -> None:
        self._stop_flag = True

    def request_reconcile(self) -> None:
        """Ask the running EngineWorker to run an immediate Core reconciliation cycle."""
        self._reconcile_requested = True

    def request_state_repair(
        self,
        *,
        action: str,
        contract_id: str = "",
        snapshot: AccountSnapshot | None = None,
        current_trading_day: str = "",
        min_stuck_seconds: float = 60.0,
        reason: str = "",
        timeout: float = 8.0,
    ) -> dict[str, Any]:
        """Execute a single-writer state repair on the strategy worker thread with bounded wait."""
        if not self.isRunning() or self._stop_flag:
            return {"ok": False, "code": "E_ENGINE_NOT_RUNNING", "message": "策略引擎未在运行"}
        done = threading.Event()
        box: dict[str, Any] = {}
        payload = {
            "action": action,
            "contract_id": contract_id,
            "snapshot": snapshot,
            "current_trading_day": current_trading_day,
            "min_stuck_seconds": min_stuck_seconds,
            "reason": reason,
        }
        with self._repair_lock:
            if self._pending_repair is not None:
                return {"ok": False, "code": "E_BUSY", "message": "已有状态修复请求正在排队执行"}
            self._pending_repair = (payload, done, box)
        if not done.wait(timeout=max(1.0, float(timeout))):
            with self._repair_lock:
                if self._pending_repair is not None and self._pending_repair[1] is done:
                    self._pending_repair = None
            return {"ok": False, "code": "E_TIMEOUT", "message": "策略内核单写者状态修复超时"}
        return dict(box.get("result") or {"ok": False, "code": "E_TOOL_ERROR", "message": "状态修复无返回结果"})

    def _ensure_bridge_prepared(self) -> None:
        """Auto-connect or launch-and-login bridge on engine start without blocking startup."""
        if self._stop_flag:
            return
        status = self.bridge.get_status()
        if status.connected:
            return
        try:
            self.bridge.connect()
            return
        except Exception as connect_exc:
            if self._stop_flag:
                return
            relaunch_allowed = getattr(self.bridge, "auto_relaunch_enabled", True) is not False
            launch_fn = getattr(self.bridge, "launch_and_login", None)
            if callable(launch_fn) and relaunch_allowed:
                try:
                    self.log_line.emit("交易终端未连接，正在自动启动并登录模拟账户...")
                    launch_fn()
                    return
                except Exception as launch_exc:
                    if getattr(launch_exc, "code", None) == "E_WH6_LAUNCH_EXHAUSTED":
                        self.log_line.emit(f"[ERROR] {launch_exc}")
                    else:
                        self.log_line.emit(f"[WARN] 自动启动/登录暂未完成，进入后台恢复重试: {launch_exc}")
                    self.bridge_error.emit(str(launch_exc))
                    return
            self.log_line.emit(f"[WARN] 交易终端暂未连接，进入后台恢复重试: {connect_exc}")
            self.bridge_error.emit(str(connect_exc))

    def update_trade_settings(self, new_trade: dict[str, Any]) -> None:
        """Atomically deliver a fresh trade settings snapshot to the running runner."""
        snap = dict(new_trade)
        with self._runner_lock:
            if self._runner is not None:
                self._runner.update_settings(snap)
            else:
                self._staged_trade = snap

    def run(self) -> None:
        runner: MultiSymbolRunner | None = None
        crashed_reason: str | None = None
        crash_fatal = False
        try:
            with self._runner_lock:
                initial_trade = dict(self._staged_trade or self.config["trade"])
                self._staged_trade = None
            active_bridge_name = self.bridge.get_status().bridge_name
            runner = MultiSymbolRunner(
                ctp_front=self.config.get("ctp_front", "tcp://182.254.243.31:30011"),
                ctp_front_fallbacks=tuple(self.config.get("ctp_front_fallbacks") or ()),
                symbols=self.config["symbols"],
                settings=initial_trade,
                bridge=self.bridge,
                market_feed=self.market_feed,
                calendar=self.calendar,
                state_path=resolve_bridge_state_path(
                    self.config,
                    active_bridge_name,
                    base=self.base_dir,
                ),
                broker_id=self.config.get("broker_id", "9999"),
                check_execution_allowed=lambda: (not self._stop_flag, "STRATEGY_STOPPED"),
            )
            with self._runner_lock:
                self._runner = runner
                if self._staged_trade is not None:
                    runner.update_settings(self._staged_trade)
                    self._staged_trade = None
            if self._stop_flag:
                return
            self._ensure_bridge_prepared()
            if self._stop_flag:
                return
            status = self.bridge.get_status()
            self.log_line.emit(
                f"启动策略引擎: bridge={status.bridge_name} | account={status.account_id or '--'} | "
                f"mode=LIVE | feed={runner.ctp_front}"
            )
            runner.start()
            last_status = 0.0
            last_bridge_warn = 0.0
            while not self._stop_flag:
                pending_repair = None
                with self._repair_lock:
                    if self._pending_repair is not None:
                        pending_repair = self._pending_repair
                        self._pending_repair = None
                if pending_repair is not None:
                    repair_kwargs, repair_done, repair_box = pending_repair
                    try:
                        repair_box["result"] = runner.repair_state(**repair_kwargs)
                    except Exception as repair_exc:
                        repair_box["result"] = {
                            "ok": False,
                            "code": "E_TOOL_ERROR",
                            "message": f"状态修复执行异常: {translate_exception(repair_exc)}",
                        }
                    finally:
                        repair_done.set()
                force_reconcile = self._reconcile_requested
                if force_reconcile:
                    self._reconcile_requested = False
                try:
                    if force_reconcile and hasattr(runner, "reconcile_now"):
                        events = runner.reconcile_now()
                    else:
                        events = runner.step()
                except BridgeError as exc:
                    now = datetime.now().timestamp()
                    if now - last_bridge_warn >= 5.0:
                        last_bridge_warn = now
                        self.log_line.emit(f"[WARN] 交易终端暂不可用，等待自动恢复: {translate_exception(exc)}")
                        self.bridge_error.emit(str(exc))
                    self.msleep(1000)
                    continue
                if events:
                    self.tick_events.emit(events)
                now = datetime.now().timestamp()
                if now - last_status >= 1.0:
                    last_status = now
                    self.feed_status.emit(runner.client.status())
                self.msleep(100)
        except Exception as exc:
            crashed_reason = translate_exception(exc)
            crash_fatal = isinstance(exc, StateStoreError)
            self.log_line.emit(f"[ERROR] 引擎异常退出: {crashed_reason}")
        finally:
            with self._repair_lock:
                if self._pending_repair is not None:
                    _, repair_done, repair_box = self._pending_repair
                    self._pending_repair = None
                    repair_box["result"] = {
                        "ok": False,
                        "code": "E_ENGINE_STOPPED",
                        "message": "策略引擎已退出，状态修复请求未执行",
                    }
                    repair_done.set()
            with self._runner_lock:
                self._runner = None
            if runner is not None:
                try:
                    runner.stop()
                except Exception as exc:
                    self.log_line.emit(f"[WARN] 停止引擎时发生异常: {translate_exception(exc)}")
            self.feed_status.emit({"state": "STOPPED"})
            self.log_line.emit("行情与策略引擎已停止")
            if crashed_reason is not None and not self._stop_flag:
                self.exited_unexpectedly.emit(crashed_reason, crash_fatal)
            self.stopped_cleanly.emit()


class WorkbenchEngineController(QObject):
    """Coordinates EngineWorker, AccountRefreshWorker, calendar loading, and safe deferred shutdown."""

    tick_events = Signal(list)
    feed_status = Signal(dict)
    log_line = Signal(str)
    bridge_error = Signal(str)
    engine_crashed = Signal(str)
    engine_restarting = Signal(int, float, str)
    engine_stopped = Signal()
    account_snapshot_ready = Signal(object, object, object)
    account_refresh_failed = Signal(str, object, object)
    deferred_close_ready = Signal()
    deferred_close_failed = Signal(str)

    def __init__(
        self,
        config: Mapping[str, Any],
        config_path: Path,
        *,
        base_dir: Path | None = None,
        market_feed: MarketFeed | None = None,
        calendar: TradingCalendar | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.base_dir = base_dir
        self.market_feed = market_feed
        self.calendar, self.calendar_diagnostic, self.calendar_load_failed = load_trading_calendar(
            config,
            config_path,
            base_dir=base_dir,
            injected_calendar=calendar,
        )
        self.engine_worker: EngineWorker | None = None
        self.account_worker: AccountRefreshWorker | None = None
        self.closing_pending: bool = False
        self.desired_running: bool = False
        self.restart_backoff_seconds: tuple[float, ...] = (2.0, 5.0, 10.0, 30.0)
        self.restart_stable_reset_seconds: float = 60.0
        self._active_config: Mapping[str, Any] | None = None
        self._active_bridge: TradingBridge | None = None
        self._restart_count: int = 0
        self._restart_backoff_step: int = 0
        self._last_worker_started_at: float = 0.0
        self._last_crash_reason: str = ""
        self._restart_timer = QTimer(self)
        self._restart_timer.setSingleShot(True)
        self._restart_timer.timeout.connect(self._on_auto_restart_timer)
        self.close_account_wait_ms: int = 2000
        self.close_worker_wait_ms: int = 5000
        self.close_bridge_retry_interval_ms: int = 250
        self.close_bridge_max_retries: int = 8
        self.close_deferred_timeout_ms: int = 8000
        self._close_bridge_retries: int = 0
        self._closing_bridge: TradingBridge | None = None
        self._deferred_close_connected: set[int] = set()
        self._close_retry_timer = QTimer(self)
        self._close_retry_timer.timeout.connect(self._on_bridge_disconnect_retry)
        self._deferred_close_timeout_timer = QTimer(self)
        self._deferred_close_timeout_timer.setSingleShot(True)
        self._deferred_close_timeout_timer.timeout.connect(self._on_deferred_close_timeout)

    def is_running(self) -> bool:
        return self.engine_worker is not None and self.engine_worker.isRunning()

    def has_active_threads(self) -> bool:
        acct_running = self.account_worker is not None and self.account_worker.isRunning()
        return self.is_running() or acct_running

    def _spawn_worker(self, config: Mapping[str, Any], *, bridge: TradingBridge) -> EngineWorker:
        worker = EngineWorker(
            config,
            bridge=bridge,
            market_feed=self.market_feed,
            calendar=self.calendar,
            base_dir=self.base_dir,
        )
        worker.tick_events.connect(self.tick_events)
        worker.feed_status.connect(self.feed_status)
        worker.log_line.connect(self.log_line)
        worker.bridge_error.connect(self.bridge_error)
        worker.exited_unexpectedly.connect(self._on_worker_exited_unexpectedly)
        worker.stopped_cleanly.connect(self.engine_stopped)
        self.engine_worker = worker
        self._last_worker_started_at = time.monotonic()
        worker.start()
        return worker

    def _next_restart_delay_seconds(self) -> float:
        ladder = self.restart_backoff_seconds or (2.0,)
        idx = max(0, min(self._restart_backoff_step, len(ladder) - 1))
        return float(ladder[idx])

    def _on_worker_exited_unexpectedly(self, reason: str, fatal: bool = False) -> None:
        self._last_crash_reason = reason
        if fatal:
            # Corrupted/incompatible state requires user attention; do not spin-restart.
            self.desired_running = False
            self._restart_timer.stop()
            self._active_config = None
            self._active_bridge = None
            self.engine_crashed.emit(reason)
            return
        self.engine_crashed.emit(reason)
        if not self.desired_running or self.closing_pending:
            return
        if self._active_bridge is None or self._active_config is None:
            return
        if (
            self._last_worker_started_at > 0.0
            and (time.monotonic() - self._last_worker_started_at) >= self.restart_stable_reset_seconds
        ):
            self._restart_backoff_step = 0
        delay_s = self._next_restart_delay_seconds()
        self._restart_count += 1
        self._restart_backoff_step += 1
        self.log_line.emit(
            f"[WARN] 策略引擎异常退出，将在 {delay_s:.1f}s 后自动恢复 (第 {self._restart_count} 次): {reason}"
        )
        self._restart_timer.start(max(10, int(delay_s * 1000)))

    def _on_auto_restart_timer(self) -> None:
        if not self.desired_running or self.closing_pending:
            return
        if self._active_bridge is None or self._active_config is None:
            return
        if self.is_running():
            # Wait for previous worker thread to exit completely before spawning replacement.
            self._restart_timer.start(250)
            return
        delay_s = self._next_restart_delay_seconds()
        self.engine_restarting.emit(self._restart_count, delay_s, self._last_crash_reason)
        self.log_line.emit(f"正在自动恢复策略引擎 (第 {self._restart_count} 次)")
        self._spawn_worker(self._active_config, bridge=self._active_bridge)

    @staticmethod
    def _set_bridge_auto_relaunch(bridge: TradingBridge | None, enabled: bool) -> None:
        setter = getattr(bridge, "set_auto_relaunch_enabled", None)
        if callable(setter):
            setter(bool(enabled))

    def start_engine(self, config: Mapping[str, Any], *, bridge: TradingBridge) -> bool:
        if self.is_running() or self.closing_pending:
            return False
        self._restart_timer.stop()
        self.desired_running = True
        self._active_config = config
        self._active_bridge = bridge
        self._restart_count = 0
        self._restart_backoff_step = 0
        self._last_crash_reason = ""
        self._set_bridge_auto_relaunch(bridge, True)
        self._spawn_worker(config, bridge=bridge)
        return True

    def stop_engine(self) -> bool:
        was_desired = self.desired_running or self._restart_timer.isActive()
        self.desired_running = False
        self._restart_timer.stop()
        active_bridge = self._active_bridge
        self._active_config = None
        self._active_bridge = None
        self._set_bridge_auto_relaunch(active_bridge, False)
        if self.engine_worker is None:
            return was_desired
        worker_running = self.engine_worker.isRunning()
        self.engine_worker.request_stop()
        return worker_running or was_desired

    def request_reconcile(self) -> bool:
        """Ask the running strategy engine to run an immediate Core reconciliation cycle."""
        if not self.is_running() or self.engine_worker is None:
            return False
        self.engine_worker.request_reconcile()
        return True

    def reconcile_stopped(
        self,
        *,
        state_path: Path,
        snapshot: AccountSnapshot | None,
        bridge: TradingBridge | None = None,
        now_ts: float | None = None,
    ) -> ReconcilePendingResult:
        """Run Core stopped-mode pending-order reconciliation without writing state.json from UI."""
        if self.is_running():
            return ReconcilePendingResult(
                ok=False,
                states={},
                error_stage="running",
                error_message="策略引擎运行中，请通过策略内核请求即时核对",
            )
        return reconcile_pending_orders_once(state_path, snapshot, now_ts=now_ts, bridge=bridge)

    def repair_state(
        self,
        *,
        state_path: Path,
        action: str,
        contract_id: str = "",
        snapshot: AccountSnapshot | None = None,
        configured_contracts: tuple[str, ...] | list[str] = (),
        symbols_by_contract: Mapping[str, Mapping[str, Any]] | None = None,
        current_trading_day: str = "",
        min_stuck_seconds: float = 60.0,
        reason: str = "",
        timeout: float = 8.0,
    ) -> dict[str, Any]:
        """Run a controlled single-writer state repair via the active worker or Core persisted store."""
        if self.is_running() and self.engine_worker is not None:
            return self.engine_worker.request_state_repair(
                action=action,
                contract_id=contract_id,
                snapshot=snapshot,
                current_trading_day=current_trading_day,
                min_stuck_seconds=min_stuck_seconds,
                reason=reason,
                timeout=timeout,
            )
        return repair_persisted_state(
            state_path,
            action=action,
            contract_id=contract_id,
            snapshot=snapshot,
            configured_contracts=configured_contracts,
            symbols_by_contract=symbols_by_contract,
            current_trading_day=current_trading_day,
            min_stuck_seconds=min_stuck_seconds,
            reason=reason,
        )

    def update_trade_settings(self, snapshot: dict[str, Any]) -> None:
        if self.engine_worker is not None and hasattr(self.engine_worker, "update_trade_settings"):
            self.engine_worker.update_trade_settings(snapshot)

    def schedule_account_refresh(self, bridge: TradingBridge, *, attempt_connect: bool = True) -> bool:
        if self.closing_pending:
            return False
        if self.account_worker is not None and self.account_worker.isRunning():
            return False
        worker = AccountRefreshWorker(bridge, attempt_connect=attempt_connect)
        worker.snapshot_ready.connect(self.account_snapshot_ready)
        worker.refresh_failed.connect(self.account_refresh_failed)
        self.account_worker = worker
        worker.start()
        return True

    def cancel_deferred_close_timers(self) -> None:
        """Stop all deferred-close timers (used during force close)."""
        self._close_retry_timer.stop()
        self._stop_deferred_close_timeout_timer()

    def _stop_deferred_close_timeout_timer(self) -> None:
        timer = getattr(self, "_deferred_close_timeout_timer", None)
        if timer is not None:
            timer.stop()

    def _on_deferred_close_timeout(self) -> None:
        """Emit deferred_close_failed when a blocked QThread never exits within the bounded window."""
        if not self.closing_pending:
            return
        acct_running = self.account_worker is not None and self.account_worker.isRunning()
        worker_running = self.engine_worker is not None and self.engine_worker.isRunning()
        if not acct_running and not worker_running:
            self._on_pending_close_thread_finished()
            return
        pending_parts: list[str] = []
        if acct_running:
            pending_parts.append("账户刷新线程")
        if worker_running:
            pending_parts.append("策略引擎线程")
        msg = (
            f"[ERROR] 延迟退出超时，以下后台线程仍阻塞 ({', '.join(pending_parts)})；"
            "可能是 WH6 终端或 COM 接口无响应，您可以选择强制退出或继续等待"
        )
        self.log_line.emit(msg)
        self.deferred_close_failed.emit(msg)

    def _on_pending_close_thread_finished(self) -> None:
        if not self.closing_pending:
            return
        acct_running = self.account_worker is not None and self.account_worker.isRunning()
        worker_running = self.engine_worker is not None and self.engine_worker.isRunning()
        if not acct_running and not worker_running:
            self._close_retry_timer.stop()
            self._stop_deferred_close_timeout_timer()
            self.deferred_close_ready.emit()

    def _on_bridge_disconnect_retry(self) -> None:
        """Bounded Qt timer retry when workers exited but only bridge.disconnect() timed out (R06-a)."""
        if not self.closing_pending or self._closing_bridge is None:
            self._close_retry_timer.stop()
            return
        if self.has_active_threads():
            return
        try:
            disc_res = self._closing_bridge.disconnect()
        except Exception:
            disc_res = False
        if disc_res is not False:
            self._close_retry_timer.stop()
            self._stop_deferred_close_timeout_timer()
            self._closing_bridge = None
            self._close_bridge_retries = 0
            self.deferred_close_ready.emit()
            return
        self._close_bridge_retries += 1
        if self._close_bridge_retries >= max(1, int(self.close_bridge_max_retries)):
            self._close_retry_timer.stop()
            msg = (
                f"[ERROR] Bridge/Watchdog 断开重试已达上限 ({self._close_bridge_retries} 次) 仍未解除阻塞；"
                "已保留后台引用并禁止重新启动策略，请排查 WH6 阻塞后再次点击关闭窗口重试退出"
            )
            self.log_line.emit(msg)
            self.deferred_close_failed.emit(msg)

    def _connect_deferred_close(self, thread_obj: Any) -> None:
        if thread_obj is None or not hasattr(thread_obj, "finished"):
            return
        tid = id(thread_obj)
        if tid in self._deferred_close_connected:
            return
        try:
            thread_obj.finished.connect(self._on_pending_close_thread_finished)
            self._deferred_close_connected.add(tid)
        except Exception:
            pass

    def request_shutdown(self, bridge: TradingBridge) -> ShutdownResult:
        """Stop workers and disconnect bridge safely; defer close if any thread/watchdog times out."""
        self.desired_running = False
        self._restart_timer.stop()
        self._active_config = None
        self._active_bridge = None
        self._set_bridge_auto_relaunch(bridge, False)
        self._close_retry_timer.stop()
        self._stop_deferred_close_timeout_timer()

        # Connect deferred-close handlers BEFORE wait() to eliminate TOCTOU lost-signal races
        # when one worker exits while waiting on the other.
        if self.account_worker is not None and self.account_worker.isRunning():
            self._connect_deferred_close(self.account_worker)
        if self.engine_worker is not None and self.engine_worker.isRunning():
            self._connect_deferred_close(self.engine_worker)

        if self.engine_worker is not None and self.engine_worker.isRunning():
            self.engine_worker.request_stop()

        if self.account_worker is not None and self.account_worker.isRunning():
            self.account_worker.wait(self.close_account_wait_ms)

        if self.engine_worker is not None and self.engine_worker.isRunning():
            self.engine_worker.wait(self.close_worker_wait_ms)

        # Re-check actual liveness AFTER both waits (account_worker may have exited during engine wait).
        account_stopped = not (self.account_worker is not None and self.account_worker.isRunning())
        worker_stopped = not (self.engine_worker is not None and self.engine_worker.isRunning())

        bridge_stopped = True
        if account_stopped and worker_stopped:
            try:
                disc_res = bridge.disconnect()
                bridge_stopped = disc_res is not False
            except Exception:
                bridge_stopped = False
        else:
            bridge_stopped = False
            stop_wd = getattr(bridge, "stop_watchdog", None)
            if callable(stop_wd):
                try:
                    stop_wd()
                except Exception:
                    pass

        if account_stopped and worker_stopped and bridge_stopped:
            self.closing_pending = False
            self._closing_bridge = None
            self._close_bridge_retries = 0
            return ShutdownResult(completed=True)

        self.closing_pending = True
        # Re-check once after arming closing_pending ONLY if a worker was still running above
        # and exited right before closing_pending flipped to True (avoids double disconnect call).
        if (not account_stopped or not worker_stopped) and not self.has_active_threads():
            account_stopped = True
            worker_stopped = True
            try:
                disc_res = bridge.disconnect()
            except Exception:
                disc_res = False
            if disc_res is not False:
                self.closing_pending = False
                self._closing_bridge = None
                self._close_bridge_retries = 0
                return ShutdownResult(completed=True)
            bridge_stopped = False

        pending_parts: list[str] = []
        if not account_stopped:
            pending_parts.append("账户刷新线程")
            self._connect_deferred_close(self.account_worker)
        if not worker_stopped:
            pending_parts.append("策略引擎线程")
            self._connect_deferred_close(self.engine_worker)
        if not account_stopped or not worker_stopped:
            timeout_timer = getattr(self, "_deferred_close_timeout_timer", None)
            if timeout_timer is not None:
                timeout_ms = max(50, int(getattr(self, "close_deferred_timeout_ms", 8000)))
                timeout_timer.start(timeout_ms)
        if account_stopped and worker_stopped and not bridge_stopped:
            pending_parts.append("Bridge/Watchdog")
            # R06-a (AUD-06): All QThreads already exited so no finished signal will fire;
            # schedule bounded Qt timer retry for bridge.disconnect().
            self._closing_bridge = bridge
            self._close_bridge_retries = 0
            self._close_retry_timer.start(max(10, int(self.close_bridge_retry_interval_ms)))
        msg = (
            f"[WARN] 停止超时，以下后台任务尚未退出 ({', '.join(pending_parts)})；"
            "已延迟关闭窗口并保留引用，待阻塞解除后将自动完成退出"
        )
        return ShutdownResult(completed=False, pending_parts=tuple(pending_parts), message=msg)
