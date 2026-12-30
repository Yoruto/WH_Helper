"""Deterministic L1/L2 recovery manager for WH6 simulation terminals."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
import time
from typing import Any, Callable

from bridges.wh6.guard import WH6SafetyError, verify_simulation_process
from bridges.wh6.launcher import launch_and_login_wh6
from bridges.wh6.ui_tree import (
    DialogObservation,
    PopupCategory,
    PopupGuard,
    ScreenClassifier,
    UIRouter,
    WH6UIMap,
    collect_dialogs,
    collect_visible_windows,
    dismiss_dialog,
    execute_ui_transition,
    load_ui_map,
)
from bridges.wh6.window import (
    close_order_small_windows,
    ensure_account_window,
    find_account_window,
    find_order_small_windows,
)
from contracts import BridgeError

_BEIJING = timezone(timedelta(hours=8))
_RECONNECT_KEYWORDS = ("断线", "连接断开", "网络断开", "登录失效", "异地登录", "会话超时")
_MANUAL_AUTH_ERROR_CODES = frozenset(
    {
        "E_CAPTCHA_REQUIRED",
        "E_WH6_AMBIGUOUS_PROCESS",
        "E_WH6_ACCOUNT_MISMATCH",
        "E_INVALID_CREDENTIALS",
        "E_WH6_LOGIN_FAILED",
    }
)
_BACKOFF_LADDER: tuple[float, ...] = (2.0, 5.0, 10.0, 30.0)


def compute_backoff_seconds(step: int, base_cooldown: float = 5.0) -> float:
    """Compute bounded retry backoff (2s -> 5s -> 10s -> 30s; 0s when base_cooldown == 0)."""
    if base_cooldown <= 0.0:
        return 0.0
    idx = max(0, min(int(step), len(_BACKOFF_LADDER) - 1))
    return _BACKOFF_LADDER[idx]


def is_china_futures_trading_time(now: datetime | None = None) -> bool:
    """Return True during China futures day/night active windows (including 5-10 min buffers)."""
    bj = (now or datetime.now(_BEIJING)).astimezone(_BEIJING)
    wd = bj.weekday()  # Mon=0 .. Sun=6
    hhmm = bj.hour * 100 + bj.minute

    # Saturday early morning night-session tail (00:00 - 02:35)
    if wd == 5:
        return hhmm <= 235
    if wd == 6:
        return False

    # Mon-Fri day sessions: 08:50-11:35, 12:55-15:20 (covers CFFEX 13:00-15:15 + commodity 13:30-15:00)
    if 850 <= hhmm <= 1135 or 1255 <= hhmm <= 1520:
        return True
    # Mon-Fri night sessions: 20:50-23:59, Tue-Fri early morning 00:00-02:35
    if hhmm >= 2050:
        return True
    if wd in {1, 2, 3, 4} and hhmm <= 235:
        return True
    return False


@dataclass(frozen=True)
class RecoveryConfig:
    """Configuration for WH6 deterministic watchdog & recovery."""

    enabled: bool = True
    check_interval_seconds: float = 2.0
    max_retries: int = 3
    max_launch_failures: int = 3
    retry_cooldown_seconds: float = 5.0
    operation_timeout_seconds: float = 25.0
    non_trading_silent: bool = True

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "RecoveryConfig":
        data = raw or {}
        return cls(
            enabled=bool(data.get("enabled", True)),
            check_interval_seconds=max(0.2, float(data.get("check_interval_seconds", 2.0))),
            max_retries=max(1, int(data.get("max_retries", 3))),
            max_launch_failures=max(1, int(data.get("max_launch_failures", 3))),
            retry_cooldown_seconds=max(0.0, float(data.get("retry_cooldown_seconds", 5.0))),
            operation_timeout_seconds=max(1.0, float(data.get("operation_timeout_seconds", 25.0))),
            non_trading_silent=bool(data.get("non_trading_silent", True)),
        )


class TerminalPhase(str, Enum):
    """Single-source-of-truth lifecycle phase for the WH6 simulation terminal."""

    IDLE_WAIT_START = "IDLE_WAIT_START"
    DISCONNECTED = "DISCONNECTED"
    LAUNCHING = "LAUNCHING"
    AUTH_BLOCKED = "AUTH_BLOCKED"
    LAUNCH_EXHAUSTED = "LAUNCH_EXHAUSTED"
    SNAPSHOT_PENDING = "SNAPSHOT_PENDING"
    DEGRADED_READ = "DEGRADED_READ"
    DEGRADED_POPUP = "DEGRADED_POPUP"
    READY = "READY"


@dataclass
class RecoveryState:
    """Mutable health & recovery state exposed by WH6Bridge."""

    phase: TerminalPhase = TerminalPhase.READY
    healthy: bool = True
    paused: bool = False
    requires_manual: bool = False
    auth_blocked: bool = False
    auto_recovering: bool = False
    snapshot_pending: bool = False
    read_degraded: bool = False
    reconcile_required: bool = False
    in_flight_uncertain: bool = False
    paused_reason: str | None = None
    last_action: str = "NONE"
    last_error: str | None = None
    retry_count: int = 0
    launch_failure_count: int = 0
    launch_exhausted: bool = False
    backoff_step: int = 0
    last_retry_at: float = 0.0
    next_retry_at: float = 0.0
    alerts: list[str] = field(default_factory=list)

    def transition(
        self,
        new_phase: TerminalPhase,
        *,
        action: str | None = None,
        error: str | None = None,
        paused_reason: str | None = None,
        alert: str | None = None,
        clear_launch_exhausted: bool = False,
    ) -> None:
        """Atomically transition lifecycle phase and keep legacy boolean flags strictly consistent.

        Never clears orthogonal order-reconciliation flags (`reconcile_required`, `in_flight_uncertain`).
        """
        self.phase = new_phase
        if new_phase == TerminalPhase.READY:
            self.healthy = True
            self.paused = False
            self.requires_manual = False
            self.auth_blocked = False
            self.auto_recovering = False
            self.snapshot_pending = False
            self.read_degraded = False
            self.paused_reason = None
            self.last_error = None
            self.retry_count = 0
            self.backoff_step = 0
            self.next_retry_at = 0.0
            if clear_launch_exhausted:
                self.launch_exhausted = False
                self.launch_failure_count = 0
        elif new_phase == TerminalPhase.AUTH_BLOCKED:
            self.healthy = False
            self.paused = True
            self.requires_manual = True
            self.auth_blocked = True
            self.auto_recovering = False
            if paused_reason is not None:
                self.paused_reason = paused_reason
                self.last_error = paused_reason
        elif new_phase == TerminalPhase.LAUNCH_EXHAUSTED:
            self.healthy = False
            self.paused = True
            self.requires_manual = True
            self.launch_exhausted = True
            self.auto_recovering = False
            if paused_reason is not None:
                self.paused_reason = paused_reason
                self.last_error = paused_reason
        elif new_phase == TerminalPhase.SNAPSHOT_PENDING:
            self.healthy = False
            self.paused = False
            self.requires_manual = False
            self.auth_blocked = False
            self.paused_reason = None
            self.snapshot_pending = True
            self.auto_recovering = True
            if clear_launch_exhausted:
                self.launch_exhausted = False
                self.launch_failure_count = 0
        elif new_phase == TerminalPhase.DEGRADED_POPUP:
            self.healthy = False
            self.auto_recovering = True
        elif new_phase == TerminalPhase.DEGRADED_READ:
            self.read_degraded = True
        elif new_phase == TerminalPhase.DISCONNECTED:
            self.healthy = False
            self.auto_recovering = True
        elif new_phase == TerminalPhase.IDLE_WAIT_START:
            self.healthy = False
            self.auto_recovering = False
        elif new_phase == TerminalPhase.LAUNCHING:
            self.healthy = False
            self.auto_recovering = True

        if action is not None:
            self.last_action = action
        if error is not None:
            self.last_error = error
        if alert:
            self.record_alert(alert)

    def record_alert(self, msg: str) -> None:
        stamp = datetime.now(_BEIJING).strftime("%H:%M:%S")
        entry = f"[{stamp}] {msg}"
        if not self.alerts or self.alerts[-1] != entry:
            self.alerts.append(entry)
            if len(self.alerts) > 50:
                self.alerts = self.alerts[-50:]


def _sanitize_dialog_text(text: str) -> str:
    """Mask account-like long numeric tokens and secrets from dialog text."""
    import re

    from contracts.logging_setup import redact_sensitive_text

    cleaned = redact_sensitive_text(str(text or "").strip())
    # Mask 6+ digit account/fund IDs while preserving short numbers such as prices or years.
    cleaned = re.sub(r"\b\d{6,}\b", lambda m: f"{m.group(0)[:2]}***{m.group(0)[-2:]}", cleaned)
    return cleaned[:200]


def redact_dialog_summary(
    dlg: DialogObservation,
    *,
    ui_map: WH6UIMap | None = None,
) -> dict[str, Any]:
    """Build a non-sensitive diagnostic summary for unknown/blocking popups."""
    from bridges.wh6.ui_tree.popup_guard import classify_popup

    body_texts = [_sanitize_dialog_text(t) for t in dlg.body_texts if str(t or "").strip()][:8]
    summary: dict[str, Any] = {
        "hwnd": dlg.hwnd,
        "class_name": dlg.class_name,
        "title": _sanitize_dialog_text(dlg.title)[:64],
        "button_labels": list(dlg.buttons.keys()),
        "body_count": len(dlg.body_texts),
        "body_texts": body_texts,
        "is_modal_blocking": bool(dlg.is_modal_blocking),
    }
    if ui_map is not None:
        dec = classify_popup(dlg, ui_map.popup_rules)
        summary["popup_category"] = dec.category.value
        summary["popup_rule"] = dec.rule_name
        summary["popup_action"] = dec.action
    return summary


class WH6RecoveryManager:
    """Deterministic L1/L2 recovery controller inside WH6Bridge."""

    def __init__(
        self,
        *,
        config: RecoveryConfig | None = None,
        exe_path: str = "",
        credentials_file: str = ".local/wh6_credentials.json",
        pid: int | None = None,
        ui_map: WH6UIMap | None = None,
        verify_fn: Callable[[int | None], Any] = verify_simulation_process,
        launch_fn: Callable[..., Any] = launch_and_login_wh6,
        collect_dialogs_fn: Callable[..., list[DialogObservation]] | None = None,
        collect_windows_fn: Callable[..., list[Any]] = collect_visible_windows,
        dismiss_fn: Callable[[DialogObservation, str | None], bool] = dismiss_dialog,
        ensure_account_fn: Callable[..., int] = ensure_account_window,
        find_account_fn: Callable[[int], int | None] = find_account_window,
        find_stray_order_windows_fn: Callable[[int], list[int]] = find_order_small_windows,
        close_stray_order_windows_fn: Callable[..., int] = close_order_small_windows,
        transition_fn: Callable[..., None] = execute_ui_transition,
        now_fn: Callable[[], datetime] = lambda: datetime.now(_BEIJING),
        on_process_rebound: Callable[[Any], None] | None = None,
        verify_account_fn: Callable[[int], bool] | None = None,
        auto_relaunch_enabled: bool = True,
    ) -> None:
        self.config = config or RecoveryConfig()
        self.exe_path = exe_path
        self.credentials_file = credentials_file
        self.pid = pid
        self.auto_relaunch_enabled = bool(auto_relaunch_enabled)
        self.ui_map = ui_map or load_ui_map()
        self._verify = verify_fn
        self._launch = launch_fn
        self._dismiss = dismiss_fn
        self._collect_dialogs = collect_dialogs_fn or (lambda target_pid: collect_dialogs(target_pid, self.ui_map))
        self._collect_windows = collect_windows_fn
        self._ensure_account = ensure_account_fn
        self._find_account = find_account_fn
        self._find_stray_fn = find_stray_order_windows_fn
        self._close_stray_fn = close_stray_order_windows_fn
        self._transition = transition_fn
        self._now = now_fn
        self._on_process_rebound = on_process_rebound
        self._verify_account = verify_account_fn

        self.popup_guard = PopupGuard(self.ui_map, dismiss_fn=self._dismiss)
        self.classifier = ScreenClassifier(self.ui_map)
        self.ui_router = UIRouter(
            self.ui_map,
            classifier=self.classifier,
            popup_guard=self.popup_guard,
        )
        self.state = RecoveryState()

    def reset_pause(self) -> None:
        """Clear manual pause latch after operator resolves captcha/unknown blocker (preserves launch_exhausted)."""
        self.state.reconcile_required = False
        self.state.in_flight_uncertain = False
        self.state.transition(TerminalPhase.READY, clear_launch_exhausted=False)

    def has_stray_order_windows(self, pid: int | None = None) -> bool:
        """Read-only check for leftover '下单小窗口' windows (safe for watchdog probe outside UI actor)."""
        target_pid = pid if pid is not None else self.pid
        if target_pid is None:
            return False
        try:
            return bool(self._find_stray_fn(int(target_pid)))
        except Exception:
            return False

    def close_stray_order_windows(self, pid: int | None = None) -> int:
        """Close leftover '下单小窗口' via WM_CLOSE (must be invoked serialized inside recover_step)."""
        target_pid = pid if pid is not None else self.pid
        if target_pid is None:
            return 0
        try:
            closed = int(self._close_stray_fn(int(target_pid)) or 0)
        except Exception:
            return 0
        if closed > 0:
            self.state.record_alert("已自动关闭残留的「下单小窗口」")
        return closed

    def clear_auth_blocker(self) -> None:
        """Clear manual authentication/account blocker once terminal state is verified valid."""
        self.state.auth_blocked = False
        self.state.paused = False
        self.state.requires_manual = False
        self.state.paused_reason = None
        self.state.retry_count = 0
        self.state.backoff_step = 0
        self.state.next_retry_at = 0.0
        if self.state.phase == TerminalPhase.AUTH_BLOCKED:
            self.state.phase = TerminalPhase.DISCONNECTED

    def mark_terminal_verified_ready(self, *, action: str = "HEALTHY") -> None:
        """Transition terminal lifecycle to READY after a verified live process/login is bound."""
        self.state.transition(
            TerminalPhase.READY,
            action=action,
            clear_launch_exhausted=True,
        )

    def _schedule_backoff_retry(
        self,
        now_mono: float,
        *,
        action: str,
        error: str,
        alert: str | None = None,
    ) -> str:
        """Schedule next bounded automatic retry without entering permanent manual pause."""
        if self.state.retry_count >= self.config.max_retries:
            # Current short retry budget exhausted: roll over to next round at max backoff.
            self.state.retry_count = 0
            self.state.backoff_step = len(_BACKOFF_LADDER) - 1
        delay = compute_backoff_seconds(self.state.backoff_step, self.config.retry_cooldown_seconds)
        self.state.backoff_step = min(self.state.backoff_step + 1, len(_BACKOFF_LADDER) - 1)
        self.state.last_retry_at = now_mono
        self.state.next_retry_at = now_mono + delay
        self.state.healthy = False
        self.state.auto_recovering = True
        self.state.last_action = action
        self.state.last_error = error
        if alert:
            self.state.record_alert(alert)
        return "RETRY_SCHEDULED"

    def record_launch_success(self) -> None:
        """Reset consecutive launch failure counter after a successful launch/login."""
        self.state.launch_failure_count = 0
        self.state.launch_exhausted = False

    def reset_launch_exhaustion(self) -> None:
        """Clear automatic launch exhaustion latch on explicit operator retry."""
        self.state.launch_failure_count = 0
        self.state.launch_exhausted = False
        self.state.retry_count = 0
        self.state.backoff_step = 0
        self.state.next_retry_at = 0.0
        if self.state.last_action == "LAUNCH_EXHAUSTED" and not self.state.auth_blocked:
            self.state.paused = False
            self.state.requires_manual = False
            self.state.paused_reason = None
            self.state.last_error = None
            self.state.last_action = "NONE"
            self.state.phase = TerminalPhase.DISCONNECTED

    def record_launch_failure(self, exc: Exception) -> tuple[bool, str]:
        """Record a launch/relaunch failure and latch exhaustion for the workbench lifetime."""
        limit = max(1, int(self.config.max_launch_failures))
        self.state.launch_failure_count += 1
        if self.state.launch_failure_count >= limit:
            msg = (
                f"WH6 自动拉起已连续失败 {self.state.launch_failure_count}/{limit} 次，"
                f"本次工作台运行期间不再尝试拉起；请检查终端或关闭并重新打开工作台后重试（最后错误: {exc}）"
            )
            self.state.transition(
                TerminalPhase.LAUNCH_EXHAUSTED,
                action="LAUNCH_EXHAUSTED",
                paused_reason=msg,
                alert=msg,
            )
            return True, msg
        return False, str(exc)

    def _complete_rebound_recovery(
        self,
        proc: Any,
        *,
        action: str,
        alert: str | None = None,
    ) -> str:
        self.pid = proc.pid
        if self._on_process_rebound is not None:
            self._on_process_rebound(proc)
        snapshot_ready = True
        if self._verify_account is not None:
            try:
                snapshot_ready = bool(self._verify_account(proc.pid))
            except BridgeError as exc:
                if exc.code in _MANUAL_AUTH_ERROR_CODES:
                    return self._pause(
                        f"WH6 恢复后账号/身份校验失败，需要人工确认: {exc}",
                        manual=True,
                        auth_blocked=True,
                    )
                snapshot_ready = False
                self.state.last_error = str(exc)
            except WH6SafetyError as exc:
                if exc.code == "E_WH6_ACCOUNT_MISMATCH":
                    return self._pause(
                        f"WH6 恢复后账号不匹配，需要人工确认: {exc}",
                        manual=True,
                        auth_blocked=True,
                    )
                snapshot_ready = False
                self.state.last_error = str(exc)
        if not snapshot_ready:
            self.state.transition(
                TerminalPhase.SNAPSHOT_PENDING,
                action="REBOUND_AWAITING_SNAPSHOT",
                alert="WH6 进程已重绑，账户快照暂未就绪，将继续自动查询",
                clear_launch_exhausted=True,
            )
            return "RECOVERED_SNAPSHOT_PENDING"
        self.state.transition(
            TerminalPhase.READY,
            action=action,
            alert=alert,
            clear_launch_exhausted=True,
        )
        return "RECOVERED"

    def _pause(self, reason: str, *, manual: bool = True, auth_blocked: bool = False) -> str:
        if auth_blocked:
            self.state.transition(
                TerminalPhase.AUTH_BLOCKED,
                action="PAUSED",
                paused_reason=reason,
                alert=reason,
            )
            self.state.requires_manual = manual
        else:
            self.state.healthy = False
            self.state.paused = True
            self.state.requires_manual = manual
            self.state.auth_blocked = False
            self.state.auto_recovering = False
            self.state.paused_reason = reason
            self.state.last_error = reason
            self.state.last_action = "PAUSED"
            self.state.record_alert(reason)
        return "PAUSED"

    def recover_step(self, *, force_account_tab: bool = False) -> str:
        """Run one deterministic L1/L2 inspection and automatic recovery cycle."""
        if not self.config.enabled:
            return "DISABLED"

        now_mono = time.monotonic()
        trading_active = is_china_futures_trading_time(self._now())

        # True manual auth blockers (captcha / account mismatch / ambiguous process)
        # do NOT repeat login attempts, but still allow read-only resolution detection.
        # Benign SAFE_DISMISS dialogs (e.g. update tips / disclaimers) are swept first so they
        # cannot permanently pin auth_blocked after the operator finishes logging in.
        if self.state.auth_blocked:
            try:
                proc = self._verify(self.pid)
                dialogs = self._collect_dialogs(proc.pid)
                if dialogs:
                    decs = self.popup_guard.sweep(dialogs, allow_expected_confirm=False)
                    if self.popup_guard.has_execution_blocker(dialogs, decs) is not None:
                        return "MANUAL_AUTH_REQUIRED"
                self.clear_auth_blocker()
            except WH6SafetyError:
                return "MANUAL_AUTH_REQUIRED"

        proc = None
        try:
            proc = self._verify(self.pid)
            pid_changed = self.pid != proc.pid
            self.pid = proc.pid
            if pid_changed and self._on_process_rebound is not None:
                self._on_process_rebound(proc)
        except WH6SafetyError as exc:
            if exc.code == "E_WH6_ACCOUNT_MISMATCH":
                return self._pause(f"WH6 账号不匹配，需要人工确认: {exc}", manual=True, auth_blocked=True)
            if self.state.launch_exhausted:
                self.state.healthy = False
                self.state.auto_recovering = False
                self.state.last_action = "LAUNCH_EXHAUSTED"
                return "LAUNCH_EXHAUSTED"
            # Old popup latched against a process that has exited/logged out cannot still be blocking.
            if self.state.phase == TerminalPhase.DEGRADED_POPUP:
                self.state.phase = (
                    TerminalPhase.IDLE_WAIT_START if not self.auto_relaunch_enabled else TerminalPhase.DISCONNECTED
                )
            if not self.auto_relaunch_enabled:
                self.state.healthy = False
                self.state.auto_recovering = False
                self.state.last_action = "IDLE_WAIT_STRATEGY_START"
                self.state.last_error = str(exc)
                return "IDLE_WAIT_STRATEGY_START"
            if self.config.non_trading_silent and not trading_active:
                self.state.healthy = True
                self.state.auto_recovering = False
                self.state.last_action = "IDLE_NON_TRADING"
                return "IDLE_NON_TRADING"
            if self.state.next_retry_at > now_mono:
                self.state.auto_recovering = True
                self.state.last_action = "COOLDOWN"
                return "COOLDOWN"
            if (
                self.state.last_retry_at > 0.0
                and (now_mono - self.state.last_retry_at) < self.config.retry_cooldown_seconds
                and self.state.next_retry_at == 0.0
            ):
                return "COOLDOWN"
            self.state.retry_count += 1
            self.state.last_retry_at = now_mono
            try:
                proc = self._launch(
                    exe_path=self.exe_path,
                    credentials_file=self.credentials_file,
                    pid=self.pid,
                )
                return self._complete_rebound_recovery(
                    proc,
                    action="RELAUNCHED_AND_LOGGED_IN",
                    alert="WH6 已自动重启并登录成功",
                )
            except BridgeError as launch_exc:
                if launch_exc.code in _MANUAL_AUTH_ERROR_CODES:
                    return self._pause(
                        f"WH6 自动恢复需要人工确认: {launch_exc}",
                        manual=True,
                        auth_blocked=True,
                    )
                exhausted, _msg = self.record_launch_failure(launch_exc)
                if exhausted:
                    return "LAUNCH_EXHAUSTED"
                return self._schedule_backoff_retry(
                    time.monotonic(),
                    action="RELAUNCH_FAILED",
                    error=str(launch_exc),
                    alert=f"WH6 自动重连暂未成功，将按退避策略继续重试: {launch_exc}",
                )
            except Exception as launch_exc:
                exhausted, _msg = self.record_launch_failure(launch_exc)
                if exhausted:
                    return "LAUNCH_EXHAUSTED"
                return self._schedule_backoff_retry(
                    time.monotonic(),
                    action="RELAUNCH_FAILED",
                    error=str(launch_exc),
                    alert=f"WH6 自动重连发生异常，将按退避策略继续重试: {launch_exc}",
                )

        # Process verified: close any stray '下单小窗口' (e.g. left over from Alt+1 login fallback)
        # before sweeping popups and verifying the standard '账户大窗口'.
        stray_closed = self.close_stray_order_windows(proc.pid)
        if stray_closed > 0 and self._find_account(proc.pid) is None:
            try:
                self._ensure_account(proc.pid, open_if_missing=True)
            except (BridgeError, WH6SafetyError):
                pass

        # Process verified: sweep popups via L1 PopupGuard
        dialogs = self._collect_dialogs(proc.pid)
        if dialogs:
            decisions = self.popup_guard.sweep(dialogs, allow_expected_confirm=False)
            for dlg, dec in zip(dialogs, decisions):
                if dec.category == PopupCategory.SAFE_DISMISS:
                    if dec.dismissed is False or dec.action == "BLOCK_AND_ALERT":
                        self.state.transition(
                            TerminalPhase.DEGRADED_POPUP,
                            action="SAFE_DISMISS_FAILED",
                            error=dec.reason,
                            alert=f"安全弹窗未能关闭，将退避重试: {dec.reason}",
                        )
                        return self._schedule_backoff_retry(
                            time.monotonic(),
                            action="SAFE_DISMISS_FAILED",
                            error=dec.reason,
                        )
                    self.state.last_action = f"DISMISSED:{dec.rule_name}"
                    continue
                if dec.category == PopupCategory.CRITICAL_ALERT:
                    joined = f"{dlg.title} {' '.join(dlg.body_texts)}"
                    is_disconnect = any(tok in joined for tok in _RECONNECT_KEYWORDS)
                    if (
                        is_disconnect
                        and self.auto_relaunch_enabled
                        and not self.state.launch_exhausted
                        and (not self.config.non_trading_silent or trading_active)
                    ):
                        self.state.healthy = False
                        self.state.snapshot_pending = True
                        btn = next((b for b in ("确定", "关闭") if b in dlg.buttons), None)
                        if btn:
                            self._dismiss(dlg, btn)
                        if self.state.next_retry_at > now_mono:
                            self.state.auto_recovering = True
                            return "COOLDOWN"
                        self.state.retry_count += 1
                        self.state.last_retry_at = now_mono
                        self.state.last_action = "DISCONNECT_RECOVERING"
                        self.state.auto_recovering = True
                        self.state.record_alert(f"检测到断线/会话异常，尝试自动重连: {dec.reason}")
                        try:
                            new_proc = self._launch(
                                exe_path=self.exe_path,
                                credentials_file=self.credentials_file,
                                pid=self.pid,
                            )
                            return self._complete_rebound_recovery(
                                new_proc,
                                action="RECONNECTED",
                            )
                        except BridgeError as rec_exc:
                            if rec_exc.code in _MANUAL_AUTH_ERROR_CODES:
                                return self._pause(
                                    f"重连需要人工确认: {rec_exc}",
                                    manual=True,
                                    auth_blocked=True,
                                )
                            exhausted, _msg = self.record_launch_failure(rec_exc)
                            if exhausted:
                                return "LAUNCH_EXHAUSTED"
                            return self._schedule_backoff_retry(
                                time.monotonic(),
                                action="DISCONNECT_RETRY_SCHEDULED",
                                error=str(rec_exc),
                                alert=f"断线重连暂未成功，将继续自动重试: {rec_exc}",
                            )
                        except Exception as rec_exc:
                            exhausted, _msg = self.record_launch_failure(rec_exc)
                            if exhausted:
                                return "LAUNCH_EXHAUSTED"
                            return self._schedule_backoff_retry(
                                time.monotonic(),
                                action="DISCONNECT_RETRY_SCHEDULED",
                                error=str(rec_exc),
                                alert=f"断线重连发生异常，将继续自动重试: {rec_exc}",
                            )
                    self.state.record_alert(f"收到关键交易提示: {dec.reason}")
                    self.state.last_error = dec.reason
                    self.state.last_action = "CRITICAL_ALERT_LOGGED"
                    return "ALERT_LOGGED"
                if dec.category == PopupCategory.EXPECTED_CONFIRM and dec.action == "BLOCK_AND_ALERT":
                    summary = redact_dialog_summary(dlg)
                    self.state.transition(
                        TerminalPhase.DEGRADED_POPUP,
                        action="UNEXPECTED_CONFIRM_OBSERVED",
                        error=f"非预期交易确认弹窗阻塞: {summary}",
                        alert=f"观察到非预期交易确认弹窗，已拦截并等待处理: {summary}",
                    )
                    return "ALERT_LOGGED"
                if dec.category == PopupCategory.UNKNOWN:
                    summary = redact_dialog_summary(dlg)
                    self.state.retry_count += 1
                    self.state.transition(
                        TerminalPhase.DEGRADED_POPUP,
                        action="UNKNOWN_POPUP_OBSERVED",
                        error=f"未知弹窗阻塞: {summary}",
                        alert=f"观察到未知弹窗，继续监控恢复: {summary}",
                    )
                    return "UNKNOWN_POPUP"

        needs_account_verify = (
            self.state.snapshot_pending
            or not self.state.healthy
            or self.state.auto_recovering
            or self.state.read_degraded
            or self.state.launch_exhausted
            or self.state.phase == TerminalPhase.DEGRADED_POPUP
            or self.state.last_action
            in {
                "UNKNOWN_POPUP_OBSERVED",
                "UNEXPECTED_CONFIRM_OBSERVED",
                "RELAUNCH_FAILED",
                "DISCONNECT_RETRY_SCHEDULED",
                "REBOUND_AWAITING_SNAPSHOT",
                "READ_TIMEOUT_DEGRADED",
                "SAFE_DISMISS_FAILED",
                "LAUNCH_EXHAUSTED",
                "COOLDOWN",
            }
        )
        if needs_account_verify and self._verify_account is not None:
            if self.state.last_action == "REBOUND_AWAITING_SNAPSHOT" and self.state.next_retry_at > now_mono:
                return "RECOVERED_SNAPSHOT_PENDING"
            try:
                if bool(self._verify_account(proc.pid)):
                    self.state.transition(
                        TerminalPhase.READY,
                        action="SNAPSHOT_RECOVERED",
                        clear_launch_exhausted=True,
                    )
                else:
                    self.state.transition(
                        TerminalPhase.SNAPSHOT_PENDING,
                        action="REBOUND_AWAITING_SNAPSHOT",
                    )
                    delay = compute_backoff_seconds(self.state.backoff_step, self.config.retry_cooldown_seconds)
                    self.state.backoff_step = min(self.state.backoff_step + 1, len(_BACKOFF_LADDER) - 1)
                    self.state.last_retry_at = now_mono
                    self.state.next_retry_at = now_mono + delay
                    return "RECOVERED_SNAPSHOT_PENDING"
            except (BridgeError, WH6SafetyError) as exc:
                if isinstance(exc, BridgeError) and exc.code in _MANUAL_AUTH_ERROR_CODES:
                    return self._pause(f"账户校验失败: {exc}", manual=True, auth_blocked=True)
                self.state.transition(
                    TerminalPhase.SNAPSHOT_PENDING,
                    action="REBOUND_AWAITING_SNAPSHOT",
                    error=str(exc),
                )
                delay = compute_backoff_seconds(self.state.backoff_step, self.config.retry_cooldown_seconds)
                self.state.backoff_step = min(self.state.backoff_step + 1, len(_BACKOFF_LADDER) - 1)
                self.state.last_retry_at = now_mono
                self.state.next_retry_at = now_mono + delay
                return "RECOVERED_SNAPSHOT_PENDING"

        if force_account_tab:
            try:
                acct_hwnd = self._find_account(proc.pid)
                if acct_hwnd is None:
                    self._ensure_account(proc.pid, open_if_missing=True)
                self.ui_router.navigate_to(
                    "ACCOUNT_WINDOW:TAB_POSITIONS",
                    observe_windows=lambda: self._collect_windows(proc.pid),
                    observe_dialogs=lambda: self._collect_dialogs(proc.pid),
                    execute_transition=lambda tr: self._transition(proc.pid, self.ui_map, tr, main_hwnd=proc.main_hwnd),
                )
            except (BridgeError, WH6SafetyError) as exc:
                self.state.healthy = False
                self.state.auto_recovering = True
                self.state.last_error = str(exc)
                self.state.last_action = "NAV_RECOVERY_FAILED"
                return "NAV_FAILED"

        next_action = (
            "HEALTHY"
            if self.state.last_action
            in {
                "NONE",
                "UNKNOWN_POPUP_OBSERVED",
                "UNEXPECTED_CONFIRM_OBSERVED",
                "RELAUNCH_FAILED",
                "DISCONNECT_RETRY_SCHEDULED",
                "COOLDOWN",
                "READ_TIMEOUT_DEGRADED",
                "SAFE_DISMISS_FAILED",
                "LAUNCH_EXHAUSTED",
            }
            else None
        )
        self.state.transition(
            TerminalPhase.READY,
            action=next_action,
            clear_launch_exhausted=True,
        )
        return "HEALTHY"
