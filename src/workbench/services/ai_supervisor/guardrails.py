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
    FULL_AUTONOMY_TOOLS,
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
        "reset_wh6_ui_focus",
        "close_order_small_windows",
        "sync_wh6_watchlist",
        "dismiss_non_trading_dialog",
        "repair_strategy_state",
        "cleanup_hung_or_duplicate_wh6",
        "restart_wh6_terminal",
        "request_workbench_restart",
        "request_workbench_shutdown",
    }
)

_RESTART_TOOLS = frozenset({"restart_wh6_terminal", "request_workbench_restart"})

# Defense-in-depth blocklist for button labels implying trading/risk/auth actions.
_FORBIDDEN_DIALOG_BUTTON_KEYWORDS: tuple[str, ...] = (
    "买入",
    "卖出",
    "买开",
    "卖开",
    "买平",
    "卖平",
    "平仓",
    "撤单",
    "改单",
    "下单",
    "反手",
    "清仓",
    "强平",
    "爆仓",
    "实盘",
    "登录",
    "验证",
)

_PER_TOOL_COOLDOWN_SECONDS: dict[str, float] = {
    "trigger_reconcile_now": 15.0,
    "refresh_account_snapshot": 10.0,
    "restart_ctp_worker": 60.0,
    "run_wh6_recovery_step": 30.0,
    "notify_operator": 300.0,
    "export_code_fix_report": 180.0,
    "dismiss_non_trading_dialog": 10.0,
    "close_order_small_windows": 10.0,
    "repair_strategy_state": 30.0,
    "switch_ctp_front": 120.0,
    "cleanup_hung_or_duplicate_wh6": 120.0,
}


@dataclass(frozen=True)
class GuardrailDecision:
    allowed: bool
    code: str
    reason: str
    dry_run: bool = False


class RemediationGuardrails:
    """Hard deterministic gatekeeper enforced locally around every LLM call and tool call."""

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
            "daily_usage": {},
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

    def _today_usage_bucket(self) -> dict[str, int]:
        today = str(self._today_fn())
        raw_map = self._state.get("daily_usage")
        if not isinstance(raw_map, dict):
            raw_map = {}
        entry = raw_map.get(today)
        if not isinstance(entry, dict):
            entry = {}
        return {
            "incidents": int(entry.get("incidents", 0)),
            "llm_calls": int(entry.get("llm_calls", 0)),
            "reasoner_calls": int(entry.get("reasoner_calls", 0)),
        }

    def get_daily_usage(self) -> dict[str, int]:
        bucket = self._today_usage_bucket()
        return {
            **bucket,
            "max_incidents_per_day": self.config.max_incidents_per_day,
            "max_llm_calls_per_day": self.config.max_llm_calls_per_day,
            "max_reasoner_calls_per_day": self.config.max_reasoner_calls_per_day,
        }

    def evaluate_incident_budget(self) -> GuardrailDecision:
        bucket = self._today_usage_bucket()
        if bucket["incidents"] >= self.config.max_incidents_per_day:
            return GuardrailDecision(
                False,
                "E_DAILY_INCIDENT_BUDGET",
                f"AI 运维已达今日事件处置上限（{self.config.max_incidents_per_day} 次），已自动静默降级",
            )
        return GuardrailDecision(True, "OK", "允许触发事件处置")

    def evaluate_llm_call_budget(self, *, is_reasoner: bool = False) -> GuardrailDecision:
        bucket = self._today_usage_bucket()
        if bucket["llm_calls"] >= self.config.max_llm_calls_per_day:
            return GuardrailDecision(
                False,
                "E_DAILY_LLM_BUDGET",
                f"DeepSeek 调用已达今日总上限（{self.config.max_llm_calls_per_day} 次），已自动静默降级",
            )
        if is_reasoner and bucket["reasoner_calls"] >= self.config.max_reasoner_calls_per_day:
            return GuardrailDecision(
                False,
                "E_DAILY_REASONER_BUDGET",
                f"DeepSeek Reasoner 深度推理已达今日上限（{self.config.max_reasoner_calls_per_day} 次）",
            )
        return GuardrailDecision(True, "OK", "允许发起 LLM 调用")

    def record_incident(self, *, persist: bool = True) -> None:
        today = str(self._today_fn())
        bucket = self._today_usage_bucket()
        bucket["incidents"] += 1
        self._state["daily_usage"] = {today: bucket}
        if persist:
            self._save_state()

    def record_llm_call(self, *, is_reasoner: bool = False, persist: bool = True) -> None:
        today = str(self._today_fn())
        bucket = self._today_usage_bucket()
        bucket["llm_calls"] += 1
        if is_reasoner:
            bucket["reasoner_calls"] += 1
        self._state["daily_usage"] = {today: bucket}
        if persist:
            self._save_state()

    def flush(self) -> None:
        """Persist current guardrail counters/usage to disk atomically."""
        self._save_state()

    def evaluate(
        self,
        tool_name: str,
        *,
        host: RemediationHost,
        active_error_codes: Iterable[str] = (),
        notify_key: str = "",
        tool_args: dict[str, Any] | None = None,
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

        if tool_name in FULL_AUTONOMY_TOOLS and mode in {"active", "active_safe"}:
            return GuardrailDecision(
                False,
                "E_REQUIRES_FULL_AUTONOMY",
                f"工具 {tool_name} 需要开启「极致全自动 (active_full)」模式",
            )

        if tool_name == "dismiss_non_trading_dialog" and isinstance(tool_args, dict):
            method = str(tool_args.get("method") or "click_button").strip().lower()
            if method not in {"click_button", "wm_close"}:
                return GuardrailDecision(
                    False,
                    "E_DIALOG_METHOD_INVALID",
                    f"不支持的弹窗关闭方式: {method!r}",
                )
            if method == "click_button":
                btn = str(tool_args.get("button_text") or "").strip()
                if not btn or len(btn) > 32:
                    return GuardrailDecision(
                        False,
                        "E_DIALOG_BUTTON_NOT_ALLOWED",
                        f"按钮文字无效: {btn!r}，已在本地护栏拦截",
                    )
                for bad_kw in _FORBIDDEN_DIALOG_BUTTON_KEYWORDS:
                    if bad_kw in btn:
                        return GuardrailDecision(
                            False,
                            "E_DIALOG_BUTTON_NOT_ALLOWED",
                            f"按钮 {btn!r} 包含受保护交易/风控/认证关键词 {bad_kw!r}，已在本地护栏拦截",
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
