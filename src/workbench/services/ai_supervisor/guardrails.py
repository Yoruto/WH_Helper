"""Deterministic hard guardrails, priority arbitration, and persisted circuit breakers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import time
from typing import Any, Iterable

from workbench.services.ai_supervisor.config import AISupervisorConfig
from workbench.services.ai_supervisor.protocol import (
    ALLOWED_TOOL_NAMES,
    MUTATING_TOOLS,
    READ_ONLY_TOOLS,
    RemediationHost,
)

_BEIJING = timezone(timedelta(hours=8))

# Errors that restarting WH6 or the workbench cannot fix; must escalate to operator instead.
NON_RESTARTABLE_ERROR_CODES = frozenset(
    {
        "E101",
        "E103",
        "E104",
        "E105",
        "E106",
        "E203",
        "E204",
        "E501",
        "ACCOUNT_MISMATCH",
        "E_WH6_ACCOUNT_MISMATCH",
        "E_WH6_NOT_SIMULATION",
        "E_CREDENTIALS_MISSING",
        "E_CREDENTIALS_INVALID",
        "E_INVALID_CREDENTIALS",
        "E_CAPTCHA_REQUIRED",
        "E_WH6_EXE_NOT_FOUND",
        "E_WH6_DISK_SPACE",
        "E_STATE_PERSIST_FAILED",
        "STATE_PERSIST_FAILED",
    }
)

_WRITE_SEND_SENSITIVE_TOOLS = frozenset(
    {
        "refresh_account_snapshot",
        "run_wh6_recovery_step",
        "restart_wh6_terminal",
        "request_workbench_restart",
        "request_workbench_shutdown",
    }
)

_RESTART_TOOLS = frozenset({"restart_wh6_terminal", "request_workbench_restart"})

_PER_TOOL_COOLDOWN_SECONDS: dict[str, float] = {
    "trigger_reconcile_now": 15.0,
    "refresh_account_snapshot": 10.0,
    "restart_ctp_worker": 60.0,
    "run_wh6_recovery_step": 30.0,
    "notify_operator": 300.0,
}


@dataclass(frozen=True)
class GuardrailDecision:
    allowed: bool
    code: str
    reason: str
    dry_run: bool = False


class RemediationGuardrails:
    """Hard deterministic gatekeeper enforced locally around every LLM tool call."""

    def __init__(
        self,
        state_path: Path,
        config: AISupervisorConfig,
        *,
        clock: Any | None = None,
        today_fn: Any | None = None,
    ) -> None:
        self.state_path = Path(state_path)
        self.config = config
        self._clock = clock or time.time
        self._today_fn = today_fn or (lambda: datetime.now(_BEIJING).strftime("%Y-%m-%d"))
        self._state = self._load_state()

    def _load_state(self) -> dict[str, Any]:
        default = {
            "last_called_at": {},
            "wh6_restart_ts": [],
            "workbench_restart_ts": [],
            "workbench_restart_daily": {},
            "notify_keys": {},
        }
        if not self.state_path.is_file():
            return default
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                return {**default, **raw}
        except Exception:
            pass
        return default

    def _save_state(self) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(f"{self.state_path.suffix}.tmp.{os.getpid()}")
            tmp.write_text(json.dumps(self._state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(self.state_path)
        except OSError:
            pass

    def evaluate(
        self,
        tool_name: str,
        *,
        host: RemediationHost,
        active_error_codes: Iterable[str] = (),
        notify_key: str = "",
        update_paused: bool = False,
        shutdown_paused: bool = False,
    ) -> GuardrailDecision:
        if tool_name not in ALLOWED_TOOL_NAMES:
            return GuardrailDecision(False, "E_TOOL_NOT_ALLOWED", f"工具 {tool_name!r} 不在白名单内，已硬拦截")

        mode = self.config.mode
        if mode == "disabled":
            return GuardrailDecision(False, "E_AI_DISABLED", "AI 运维模块已关闭")

        if shutdown_paused or host.is_shutting_down():
            if tool_name not in READ_ONLY_TOOLS:
                return GuardrailDecision(False, "E_SHUTTING_DOWN", "工作台正在退出，禁止执行任何 AI 处置动作")

        if update_paused or host.is_update_in_progress():
            if tool_name not in READ_ONLY_TOOLS:
                return GuardrailDecision(
                    False,
                    "E_UPDATE_IN_PROGRESS",
                    "自动更新优先进行中，已静音并拒绝 AI 写/重启动作",
                )

        if mode == "diagnose_only" and tool_name not in READ_ONLY_TOOLS:
            return GuardrailDecision(
                False,
                "E_DIAGNOSE_ONLY",
                "当前为「仅诊断」模式，禁止执行恢复、重启或外部通知动作",
            )

        if tool_name in _WRITE_SEND_SENSITIVE_TOOLS and host.is_write_send_in_flight():
            return GuardrailDecision(
                False,
                "E_BUSY_IN_FLIGHT",
                "当前正处于交易发送边界（WRITE_SEND）正常预算内，严禁中断或重启",
            )

        normalized_codes = {str(c).strip().upper() for c in active_error_codes if str(c).strip()}
        blocked_codes = sorted(normalized_codes & NON_RESTARTABLE_ERROR_CODES)
        if tool_name in _RESTART_TOOLS and blocked_codes:
            return GuardrailDecision(
                False,
                "E_NON_RESTARTABLE_ERROR",
                f"命中不可重启修复的错误码 {blocked_codes}，禁止重启，请改为 notify_operator 通知人工处理",
            )

        now = float(self._clock())
        today = str(self._today_fn())

        if mode == "dry_run" and tool_name in MUTATING_TOOLS:
            return GuardrailDecision(
                False,
                "DRY_RUN_SIMULATED",
                f"[演练模式 Dry-Run] 已记录建议调用 {tool_name}，未实际执行",
                dry_run=True,
            )

        # Cooldown checks
        if tool_name == "notify_operator":
            key = notify_key.strip() or "default"
            last_notify = float((self._state.get("notify_keys") or {}).get(key, 0.0))
            cooldown = _PER_TOOL_COOLDOWN_SECONDS["notify_operator"]
            if last_notify > 0 and now - last_notify < cooldown:
                return GuardrailDecision(
                    False,
                    "E_COOLDOWN",
                    f"相同告警在 {int(cooldown)} 秒节流窗口内已发送，跳过重复推送",
                )
        elif tool_name in _PER_TOOL_COOLDOWN_SECONDS:
            last_ts = float((self._state.get("last_called_at") or {}).get(tool_name, 0.0))
            cooldown = _PER_TOOL_COOLDOWN_SECONDS[tool_name]
            if last_ts > 0 and now - last_ts < cooldown:
                return GuardrailDecision(
                    False,
                    "E_COOLDOWN",
                    f"工具 {tool_name} 处于冷却期（剩余 {int(cooldown - (now - last_ts))}s）",
                )

        if tool_name == "restart_wh6_terminal":
            recent = [float(t) for t in self._state.get("wh6_restart_ts", []) if now - float(t) <= 900.0]
            if len(recent) >= self.config.max_wh6_restarts_per_15m:
                return GuardrailDecision(
                    False,
                    "E_CIRCUIT_BREAKER",
                    f"重启 WH6 模拟终端已达到 15 分钟熔断上限（{self.config.max_wh6_restarts_per_15m} 次）",
                )

        if tool_name == "request_workbench_restart":
            recent = [float(t) for t in self._state.get("workbench_restart_ts", []) if now - float(t) <= 1800.0]
            if len(recent) >= self.config.max_workbench_restarts_per_30m:
                return GuardrailDecision(
                    False,
                    "E_CIRCUIT_BREAKER",
                    f"重启工作台已达到 30 分钟熔断上限（{self.config.max_workbench_restarts_per_30m} 次）",
                )
            daily_map = self._state.get("workbench_restart_daily") or {}
            daily_count = int(daily_map.get(today, 0))
            if daily_count >= self.config.max_workbench_restarts_per_day:
                return GuardrailDecision(
                    False,
                    "E_CIRCUIT_BREAKER",
                    f"重启工作台已达到当日熔断上限（{self.config.max_workbench_restarts_per_day} 次）",
                )

        return GuardrailDecision(True, "OK", "允许执行")

    def record_execution(self, tool_name: str, *, notify_key: str = "") -> None:
        now = float(self._clock())
        today = str(self._today_fn())
        last_called = dict(self._state.get("last_called_at") or {})
        last_called[tool_name] = now
        self._state["last_called_at"] = last_called

        if tool_name == "notify_operator":
            keys = dict(self._state.get("notify_keys") or {})
            keys[notify_key.strip() or "default"] = now
            self._state["notify_keys"] = keys
        elif tool_name == "restart_wh6_terminal":
            recent = [float(t) for t in self._state.get("wh6_restart_ts", []) if now - float(t) <= 900.0]
            recent.append(now)
            self._state["wh6_restart_ts"] = recent
        elif tool_name == "request_workbench_restart":
            recent = [float(t) for t in self._state.get("workbench_restart_ts", []) if now - float(t) <= 1800.0]
            recent.append(now)
            self._state["workbench_restart_ts"] = recent
            daily = dict(self._state.get("workbench_restart_daily") or {})
            daily = {k: v for k, v in daily.items() if k == today}
            daily[today] = int(daily.get(today, 0)) + 1
            self._state["workbench_restart_daily"] = daily
        self._save_state()
