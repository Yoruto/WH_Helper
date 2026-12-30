"""Narrow remediation host protocol, whitelisted tool schemas, events, and NullSupervisor."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

TRIAGE_SELF_HEALED = "SELF_HEALED"
TRIAGE_NEEDS_OPERATOR = "NEEDS_OPERATOR"
TRIAGE_NEEDS_CODE_FIX = "NEEDS_CODE_FIX"
TRIAGE_DIAGNOSED_ONLY = "DIAGNOSED_ONLY"
TRIAGE_DEGRADED = "DEGRADED"

VALID_TRIAGE_OUTCOMES = frozenset(
    {
        TRIAGE_SELF_HEALED,
        TRIAGE_NEEDS_OPERATOR,
        TRIAGE_NEEDS_CODE_FIX,
        TRIAGE_DIAGNOSED_ONLY,
        TRIAGE_DEGRADED,
    }
)

READ_ONLY_TOOLS = frozenset(
    {
        "get_runtime_health",
        "get_recent_logs",
        "get_blocking_dialogs",
        "inspect_wh6_environment",
        "inspect_wh6_crash_events",
        "inspect_strategy_and_symbols",
        "probe_ctp_connectivity",
        "inspect_config_health",
        "lookup_troubleshooting_guide",
    }
)
POPUP_TOOLS = frozenset({"dismiss_non_trading_dialog"})
L1_TOOLS = frozenset(
    {
        "trigger_reconcile_now",
        "refresh_account_snapshot",
        "restart_ctp_worker",
        "reset_wh6_ui_focus",
        "close_order_small_windows",
        "sync_wh6_watchlist",
    }
)
L2_TOOLS = frozenset(
    {
        "run_wh6_recovery_step",
        "restart_wh6_terminal",
        "switch_ctp_front",
        "cleanup_hung_or_duplicate_wh6",
        "repair_wh6_exe_path",
        "disable_invalid_or_expired_symbols",
        "repair_strategy_state",
        "cleanup_stale_local_artifacts",
        "rollback_last_ai_config_change",
    }
)
L3_TOOLS = frozenset({"request_workbench_restart", "request_workbench_shutdown"})
NOTIFY_TOOLS = frozenset({"notify_operator", "export_code_fix_report"})

# Tools restricted strictly to `active_full` mode.
FULL_AUTONOMY_TOOLS = frozenset(
    {
        "dismiss_non_trading_dialog",
        "close_order_small_windows",
        "switch_ctp_front",
        "cleanup_hung_or_duplicate_wh6",
        "repair_wh6_exe_path",
        "disable_invalid_or_expired_symbols",
        "repair_strategy_state",
        "cleanup_stale_local_artifacts",
        "rollback_last_ai_config_change",
    }
)

MUTATING_TOOLS = POPUP_TOOLS | L1_TOOLS | L2_TOOLS | L3_TOOLS
ALLOWED_TOOL_NAMES = READ_ONLY_TOOLS | MUTATING_TOOLS | NOTIFY_TOOLS

# Strictly whitelisted OpenAI tool schemas.
# Order placement, cancellation, strategy control, and state.json mutation are physically absent.
WHITELISTED_TOOL_SCHEMAS: tuple[dict[str, Any], ...] = (
    # --- Domain A: Deep Read-Only Observers (zero side effects) ---
    {
        "type": "function",
        "function": {
            "name": "get_runtime_health",
            "description": "获取脱敏后的工作台、策略引擎、CTP 行情、WH6 Bridge、Watchdog 阶段、磁盘余量与最近日志摘要。",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_recent_logs",
            "description": "按来源与关键字读取脱敏后的运行日志尾部（支持 workbench / ctp_worker / crash / ai_remediation）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "source": {
                        "type": "string",
                        "enum": ["workbench", "ctp_worker", "crash", "ai_remediation"],
                        "description": "日志来源文件",
                    },
                    "level": {
                        "type": "string",
                        "description": "可选日志级别过滤，如 ERROR / WARN / INFO",
                    },
                    "keyword": {
                        "type": "string",
                        "description": "可选关键字过滤（大小写不敏感）",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "返回最大行数（1-200，默认 60）",
                    },
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_blocking_dialogs",
            "description": "获取脱敏后的 WH6 当前可见弹窗元数据（hwnd、窗口类、标题、脱敏正文、按钮列表、模态标记及 PopupGuard 分类）。",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_wh6_environment",
            "description": "只读巡检本机 WH6 模拟进程列表（PID/PPID/存活/是否无响应/是否已绑定/下单小窗口状态）、主窗口可见/最小化状态、版本及 Update 备份目录与当前阶段。",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_wh6_crash_events",
            "description": "只读查询 Windows 应用程序事件日志（EventID 1000）中最近 mytrader_wh.exe 或 WH_Helper.exe 的崩溃记录（时间、模块、异常码、偏移），用于识别终端闪退/版本兼容性崩溃。",
            "parameters": {
                "type": "object",
                "properties": {
                    "lookback_hours": {
                        "type": "integer",
                        "description": "回溯小时数（1-168，默认 24）",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "返回最大条数（1-30，默认 10）",
                    },
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_strategy_and_symbols",
            "description": "只读查询所有监控合约的启用状态、到期日校验、最近决策/未开仓/拒单原因、day_stop 与 pending_order 状态。",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "probe_ctp_connectivity",
            "description": "只读探测主 CTP 行情前置及预置备用前置的 TCP 连通性与延迟、当前行情连接状态及 ASCII flow 目录状态。",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_config_health",
            "description": "只读核验 runtime.json / trade.json / symbols.json 文件完整性、WH6 路径存在性、凭据文件存在性及磁盘剩余空间（绝不返回密码/账号明文）。",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "lookup_troubleshooting_guide",
            "description": "按需查阅 WH_Helper 内置快速定位手册与全量错误码字典（零副作用；可按主题 topic、错误码 error_code 或关键字 keyword 检索，全留空则返回主题目录）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "topic": {
                        "type": "string",
                        "enum": ["popup", "ctp", "wh6_ui", "state", "config", "crash", "modules"],
                        "description": "可选：按排障主题精确查阅（弹窗/CTP行情/WH6控件/策略状态/配置/崩溃工单/源码模块表）",
                    },
                    "error_code": {
                        "type": "string",
                        "description": "可选：查询指定错误码（如 E208、E642、E_WH6_LOCK_TIMEOUT、ACCOUNT_MISMATCH）的中文释义与处理建议",
                    },
                    "keyword": {
                        "type": "string",
                        "description": "可选：按关键字跨手册和错误码检索（如 2411、flow、day_stop、升级、OCCLUDED）",
                    },
                },
                "additionalProperties": False,
            },
        },
    },
    # --- Domain B: Safe Non-Trading Dialog Handling (active_full + dual hard guardrails) ---
    {
        "type": "function",
        "function": {
            "name": "dismiss_non_trading_dialog",
            "description": "处理除交易、风控、认证三类以外的未知 WH6 弹窗（包括系统通知、公告、断线重连提示、强制版本升级弹窗等；仅 active_full 模式）。解析弹窗标题、正文与按钮后，以「保证程序持续正常运行」为目标自主选择确认或关闭按钮（或 wm_close）；交易/风控/认证弹窗及下单类按钮由本地代码强制拦截。",
            "parameters": {
                "type": "object",
                "properties": {
                    "hwnd": {"type": "integer", "description": "从 get_blocking_dialogs 获取的目标弹窗 HWND"},
                    "method": {
                        "type": "string",
                        "enum": ["click_button", "wm_close"],
                        "description": "优先 click_button 点击最有利于程序继续正常运行的可见按钮（确认或关闭）；无合适按钮时可用 wm_close",
                    },
                    "button_text": {
                        "type": "string",
                        "description": "method=click_button 时的可见按钮文字（如 确定/确认/是/立即更新/立即升级/关闭/取消/否/稍后/我知道了 等；严禁交易/认证动作按钮）",
                    },
                    "reason": {
                        "type": "string",
                        "description": "判定该弹窗不属于交易/风控/认证及选择该按钮以保证程序正常运行的依据",
                    },
                    "suggested_rule": {
                        "type": "string",
                        "description": "可选：建议沉淀到 wh6_ui_map.json 的简短英文规则名",
                    },
                },
                "required": ["hwnd", "method", "reason"],
                "additionalProperties": False,
            },
        },
    },
    # --- Domain C/E: Controlled Remediation & Escalation ---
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
            "description": "仅重启隔离的只读 CTP 行情子进程（仅 MdApi，零交易副作用），支持先清理损坏的 ASCII flow 缓存目录。",
            "parameters": {
                "type": "object",
                "properties": {
                    "clear_flow_cache": {
                        "type": "boolean",
                        "description": "是否在重启前清理陈旧或损坏的 CTP 行情 flow 缓存目录（默认 false）",
                    },
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "reset_wh6_ui_focus",
            "description": "经单线程 STA Actor 还原最小化/被遮挡的 WH6 模拟交易窗口、复位交易面板焦点与持仓页签。",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "close_order_small_windows",
            "description": "专用窄工具（仅 active_full 模式）：仅向已绑定 WH6 模拟进程中标题为「下单小窗口」的 #32770 窗口发送 WM_CLOSE（不点击任何按钮、不触碰确认框）。",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "sync_wh6_watchlist",
            "description": "将当前启用的监控合约列表同步到 WH6 自选列表，修复合约快速切换定位失败问题。",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "switch_ctp_front",
            "description": "当主 CTP 行情前置不可达时，先备份 runtime.json，再切换至 ctp_front_fallbacks 白名单内已通过 TCP 探测的备用前置并重启只读行情进程（仅 active_full 模式）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "front_url": {
                        "type": "string",
                        "description": "白名单 ctp_front_fallbacks 内已探测可达的备用前置地址",
                    },
                    "reason": {"type": "string", "description": "切换行情前置的简明原因"},
                },
                "required": ["front_url", "reason"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cleanup_hung_or_duplicate_wh6",
            "description": "安全清理已确认无响应（Hung）或多余未绑定的 mytrader_wh.exe 模拟终端进程（仅 active_full 模式，绝不误杀其他进程）。",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "repair_wh6_exe_path",
            "description": "自动探测本机合法的 mytrader_wh.exe 路径，备份并修复 config/runtime.json 中的 bridges.wh6.exe_path（仅 active_full 模式）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "detected_path": {
                        "type": "string",
                        "description": "可选：明确指定已存在的 mytrader_wh.exe 路径，留空则自动探测",
                    },
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "disable_invalid_or_expired_symbols",
            "description": "备份 symbols.json 并停用经确定性校验确认已过期、代码非法或重复的合约（严禁停用正常有效合约，仅 active_full 模式）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "contracts": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "待校验并停用的合约代码列表；留空则自动扫描全部已过期/非法合约",
                    },
                    "reason": {"type": "string", "description": "停用原因"},
                },
                "required": ["reason"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "repair_strategy_state",
            "description": "极端故障下经由 strategy_core 单写者通道受控修复策略状态（仅 active_full 模式；执行前自动备份 state.json 并强制核验最新完整账户快照，严禁跳过已绑定真实委托号的挂单或清除当日真实风控）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "restore_corrupted_state",
                            "archive_stuck_pending_order",
                            "resync_symbol_from_snapshot",
                            "prune_orphan_or_stale_state",
                        ],
                        "description": "受控修复动作：restore_corrupted_state（从备份或新鲜快照恢复损坏的 state.json）、archive_stuck_pending_order（归档无真实委托号且账户无活动委托的长期卡死 pending_order）、resync_symbol_from_snapshot（按最新账户快照对齐僵死 position/close_plan）、prune_orphan_or_stale_state（清理无仓无单的孤儿合约或跨日脏状态）",
                    },
                    "contract_id": {
                        "type": "string",
                        "description": "目标合约代码（archive_stuck_pending_order / resync_symbol_from_snapshot 必填；其余可选）",
                    },
                    "reason": {
                        "type": "string",
                        "description": "必须修复该状态的简明技术原因与证据",
                    },
                },
                "required": ["action", "reason"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cleanup_stale_local_artifacts",
            "description": "清理 .local 下超过保留期的旧诊断包、旧 .bak/.tmp 临时文件与旧控件快照（物理排除 state.json、凭据与活动日志，仅 active_full 模式）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "max_age_days": {"type": "integer", "description": "清理超过多少天的旧临时文件（默认 7）"},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "rollback_last_ai_config_change",
            "description": "当 AI 自动修改配置后验证未改善或变差时，按备份编号原子回滚最近一次配置修改（仅 active_full 模式）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "backup_id": {"type": "string", "description": "可选：指定备份编号；留空则回滚最近一次备份"},
                },
                "additionalProperties": False,
            },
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
            "name": "export_code_fix_report",
            "description": "当确认问题属于程序代码缺陷、未捕获异常堆栈、WH6 改版控件漂移或多级自愈均失效时调用：自动打包脱敏诊断包并生成结构化改码报告（AI_CODE_FIX_REPORT.md）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "category": {
                        "type": "string",
                        "enum": ["CODE_BUG", "UI_DRIFT", "RECONCILE_DEADLOCK", "REPEATED_FAILURE"],
                        "description": "缺陷大类",
                    },
                    "root_cause": {
                        "type": "string",
                        "description": "简明中文根因假设（为什么无法靠运维解决而需改代码）",
                    },
                    "evidence_summary": {"type": "string", "description": "关键日志错误、堆栈或控件异常摘要"},
                    "suspected_modules": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "疑似涉及的源码模块路径列表（如 src/bridges/wh6/executor.py）",
                    },
                    "reproduction_steps": {"type": "string", "description": "现场触发背景与复现步骤"},
                },
                "required": ["category", "root_cause", "evidence_summary"],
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


@dataclass(frozen=True)
class SupervisorEvent:
    """Real-time fault event pushed into the supervisor wake-up queue."""

    event_type: str
    summary: str
    severity: str = "WARN"  # INFO | WARN | ERROR
    fingerprint: str = ""
    details: dict[str, Any] = field(default_factory=dict)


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
    triage: str = TRIAGE_DIAGNOSED_ONLY
    model_used: str = ""
    escalated_to_reasoner: bool = False
    fingerprint: str = ""
    verified_resolved: bool = False
    report_path: str = ""
    bundle_path: str = ""


class SupervisorProtocol(Protocol):
    @property
    def mode(self) -> str: ...

    def start(self) -> None: ...

    def stop(self, timeout: float = 0.2) -> None: ...

    def pause_for_update(self) -> None: ...

    def resume_after_update(self) -> None: ...

    def pause_for_shutdown(self) -> None: ...

    def notify_event(self, event: SupervisorEvent) -> None: ...

    def get_daily_usage(self) -> dict[str, int]: ...

    def diagnose_once(
        self,
        *,
        trigger_reason: str = "MANUAL",
        force_reasoner: bool = False,
        user_question: str = "",
    ) -> RemediationOutcome: ...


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

    def notify_event(self, event: SupervisorEvent) -> None:
        del event
        return None

    def get_daily_usage(self) -> dict[str, int]:
        return {
            "incidents": 0,
            "llm_calls": 0,
            "reasoner_calls": 0,
        }

    def diagnose_once(
        self,
        *,
        trigger_reason: str = "MANUAL",
        force_reasoner: bool = False,
        user_question: str = "",
    ) -> RemediationOutcome:
        del force_reasoner, user_question
        return RemediationOutcome(
            ok=False,
            mode="disabled",
            trigger=trigger_reason,
            summary="AI 运维模块当前未启用。",
            error="AI_DISABLED",
            triage=TRIAGE_DEGRADED,
        )
