"""Narrow remediation host protocol, whitelisted tool schemas, and NullSupervisor."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

READ_ONLY_TOOLS = frozenset({"get_runtime_health", "get_blocking_dialogs"})
L1_TOOLS = frozenset({"trigger_reconcile_now", "refresh_account_snapshot", "restart_ctp_worker"})
L2_TOOLS = frozenset({"run_wh6_recovery_step", "restart_wh6_terminal"})
L3_TOOLS = frozenset({"request_workbench_restart", "request_workbench_shutdown"})
NOTIFY_TOOLS = frozenset({"notify_operator"})

MUTATING_TOOLS = L1_TOOLS | L2_TOOLS | L3_TOOLS
ALLOWED_TOOL_NAMES = READ_ONLY_TOOLS | MUTATING_TOOLS | NOTIFY_TOOLS

# Strictly whitelisted OpenAI tool schemas.
# Order placement, cancellation, strategy control, and state.json mutation are physically absent.
WHITELISTED_TOOL_SCHEMAS: tuple[dict[str, Any], ...] = (
    {
        "type": "function",
        "function": {
            "name": "get_runtime_health",
            "description": "获取脱敏后的工作台、策略引擎、CTP 行情、WH6 Bridge 与 Watchdog 当前运行状态及最近日志摘要。",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_blocking_dialogs",
            "description": "获取脱敏后的 WH6 当前阻塞弹窗元数据（窗口类、标题、按钮列表），不含敏感账号或资金。",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "trigger_reconcile_now",
            "description": "触发策略内核执行一次立即对账，用于协调未收敛的挂单或持仓状态（无下单副作用）。",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "refresh_account_snapshot",
            "description": "发起一次只读账户快照刷新，核验终端是否已恢复可读。",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "restart_ctp_worker",
            "description": "仅重启隔离的只读 CTP 行情子进程（仅 MdApi，零交易副作用），用于行情假死或断线卡住。",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_wh6_recovery_step",
            "description": "调用既定确定性恢复步骤（WH6RecoveryManager.recover_step），按安全白名单恢复窗口、重绑进程或关闭已验证非交易提示弹窗。",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "restart_wh6_terminal",
            "description": "在轻量恢复无效且非认证/账号错误时，重启 WH6 模拟版终端并尝试重新登录（不绕过验证码）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {"type": "string", "description": "重启 WH6 模拟终端的简明技术原因"},
                },
                "required": ["reason"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "request_workbench_restart",
            "description": "最终兜底手段：安全停止并关闭工作台，由外部启动器自动重启恢复（自动更新或发单在途期间会被拒绝）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {"type": "string", "description": "需要重启工作台的明确阻塞原因"},
                },
                "required": ["reason"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "request_workbench_shutdown",
            "description": "不可自愈的严重异常兜底：安全关闭工作台且不自动重启，并通知人工介入。",
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {"type": "string", "description": "需要彻底关闭工作台的明确原因"},
                },
                "required": ["reason"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "notify_operator",
            "description": "通过钉钉和工作台告警栏向用户发送脱敏后的中文根因诊断与下一步建议（适用于验证码、账号不匹配、磁盘满等需人工介入的场景）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "severity": {"type": "string", "enum": ["INFO", "WARN", "ERROR"]},
                    "summary": {"type": "string", "description": "简短故障标题（<=60字）"},
                    "advice": {"type": "string", "description": "明确的中文原因说明与人工处理建议"},
                },
                "required": ["severity", "summary", "advice"],
                "additionalProperties": False,
            },
        },
    },
)


class RemediationHost(Protocol):
    """Narrow host boundary exposing ONLY approved observations and remediation actions."""

    def is_update_in_progress(self) -> bool: ...

    def is_shutting_down(self) -> bool: ...

    def is_user_stopped(self) -> bool: ...

    def is_write_send_in_flight(self) -> bool: ...

    def get_sanitized_health(self) -> dict[str, Any]: ...

    def get_sanitized_dialogs(self) -> list[dict[str, Any]]: ...

    def trigger_reconcile_now(self) -> dict[str, Any]: ...

    def refresh_account_snapshot(self) -> dict[str, Any]: ...

    def restart_ctp_worker(self) -> dict[str, Any]: ...

    def run_wh6_recovery_step(self) -> dict[str, Any]: ...

    def restart_wh6_terminal(self, reason: str) -> dict[str, Any]: ...

    def request_workbench_restart(self, reason: str) -> dict[str, Any]: ...

    def request_workbench_shutdown(self, reason: str) -> dict[str, Any]: ...

    def notify_operator(self, severity: str, summary: str, advice: str) -> dict[str, Any]: ...


@dataclass(frozen=True)
class RemediationOutcome:
    ok: bool
    mode: str
    trigger: str
    summary: str
    actions: tuple[dict[str, Any], ...] = ()
    error: str = ""


class SupervisorProtocol(Protocol):
    @property
    def mode(self) -> str: ...

    def start(self) -> None: ...

    def stop(self, timeout: float = 0.2) -> None: ...

    def pause_for_update(self) -> None: ...

    def resume_after_update(self) -> None: ...

    def pause_for_shutdown(self) -> None: ...

    def diagnose_once(self, *, trigger_reason: str = "MANUAL") -> RemediationOutcome: ...


class NullSupervisor:
    """Zero-overhead placeholder used when AI supervisor is disabled or absent."""

    @property
    def mode(self) -> str:
        return "disabled"

    def start(self) -> None:
        return None

    def stop(self, timeout: float = 0.2) -> None:
        del timeout
        return None

    def pause_for_update(self) -> None:
        return None

    def resume_after_update(self) -> None:
        return None

    def pause_for_shutdown(self) -> None:
        return None

    def diagnose_once(self, *, trigger_reason: str = "MANUAL") -> RemediationOutcome:
        return RemediationOutcome(
            ok=False,
            mode="disabled",
            trigger=trigger_reason,
            summary="AI 运维模块当前未启用。",
            error="AI_DISABLED",
        )
