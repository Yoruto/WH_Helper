"""Optional, non-blocking DeepSeek remediation supervisor package (zero Qt, stdlib-only)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from workbench.services.ai_supervisor.backups import BackupError, BackupRecord, ConfigBackupManager
from workbench.services.ai_supervisor.client import DeepSeekClient, LLMClientError, LLMResponse, LLMToolCall
from workbench.services.ai_supervisor.config import (
    AI_VAULT_TARGET,
    DEFAULT_BASE_URL,
    DEFAULT_MODEL,
    DEFAULT_REASONER_MODEL,
    VALID_AI_MODES,
    AISupervisorConfig,
    AISupervisorConfigError,
    AISupervisorConfigStore,
)
from workbench.services.ai_supervisor.guardrails import (
    NON_RESTARTABLE_ERROR_CODES,
    GuardrailDecision,
    RemediationGuardrails,
)
from workbench.services.ai_supervisor.observers import (
    append_popup_rule_suggestion,
    inspect_config_files,
    probe_ctp_endpoints,
    read_sanitized_logs,
    sanitize_observer_text,
)
from workbench.services.ai_supervisor.protocol import (
    ALLOWED_TOOL_NAMES,
    FULL_AUTONOMY_TOOLS,
    MUTATING_TOOLS,
    POPUP_TOOLS,
    READ_ONLY_TOOLS,
    TRIAGE_DEGRADED,
    TRIAGE_DIAGNOSED_ONLY,
    TRIAGE_NEEDS_CODE_FIX,
    TRIAGE_NEEDS_OPERATOR,
    TRIAGE_SELF_HEALED,
    VALID_TRIAGE_OUTCOMES,
    WHITELISTED_TOOL_SCHEMAS,
    NullSupervisor,
    RemediationHost,
    RemediationOutcome,
    SupervisorEvent,
    SupervisorProtocol,
)
from workbench.services.ai_supervisor.remediators import (
    cleanup_stale_local_artifacts_safe,
    disable_invalid_or_expired_symbols_safe,
    repair_wh6_exe_path_safe,
    rollback_ai_config_change_safe,
    switch_ctp_front_safe,
)
from workbench.services.ai_supervisor.reports import generate_code_fix_report
from workbench.services.ai_supervisor.runbook import (
    VALID_RUNBOOK_TOPICS,
    build_dynamic_sop_card,
    lookup_error_codes,
    lookup_troubleshooting_guide,
)
from workbench.services.ai_supervisor.supervisor import (
    AISupervisor,
    IncidentMemory,
    is_china_futures_trading_time_beijing,
)


def create_optional_supervisor(
    *,
    local_dir: Path,
    host: RemediationHost,
    config: AISupervisorConfig | None = None,
    on_audit: Callable[[str], None] | None = None,
    trading_time_fn: Callable[[], bool] | None = None,
) -> SupervisorProtocol:
    """Safely build an AISupervisor or fall back to NullSupervisor on disabled/error states."""
    try:
        resolved = config or AISupervisorConfigStore(Path(local_dir) / "ai_supervisor.json").load()
        if not resolved.enabled:
            return NullSupervisor()
        resolved_trading_fn = (
            trading_time_fn or getattr(host, "is_trading_time", None) or is_china_futures_trading_time_beijing
        )
        return AISupervisor(
            config=resolved,
            host=host,
            local_dir=Path(local_dir),
            on_audit=on_audit,
            trading_time_fn=resolved_trading_fn,
        )
    except Exception:
        return NullSupervisor()


__all__ = [
    "AISupervisor",
    "AISupervisorConfig",
    "AISupervisorConfigError",
    "AISupervisorConfigStore",
    "AI_VAULT_TARGET",
    "ALLOWED_TOOL_NAMES",
    "BackupError",
    "BackupRecord",
    "ConfigBackupManager",
    "DEFAULT_BASE_URL",
    "DEFAULT_MODEL",
    "DEFAULT_REASONER_MODEL",
    "DeepSeekClient",
    "FULL_AUTONOMY_TOOLS",
    "GuardrailDecision",
    "IncidentMemory",
    "LLMClientError",
    "LLMResponse",
    "LLMToolCall",
    "MUTATING_TOOLS",
    "NON_RESTARTABLE_ERROR_CODES",
    "NullSupervisor",
    "POPUP_TOOLS",
    "READ_ONLY_TOOLS",
    "RemediationGuardrails",
    "RemediationHost",
    "RemediationOutcome",
    "SupervisorEvent",
    "SupervisorProtocol",
    "TRIAGE_DEGRADED",
    "TRIAGE_DIAGNOSED_ONLY",
    "TRIAGE_NEEDS_CODE_FIX",
    "TRIAGE_NEEDS_OPERATOR",
    "TRIAGE_SELF_HEALED",
    "VALID_AI_MODES",
    "VALID_RUNBOOK_TOPICS",
    "VALID_TRIAGE_OUTCOMES",
    "WHITELISTED_TOOL_SCHEMAS",
    "append_popup_rule_suggestion",
    "build_dynamic_sop_card",
    "cleanup_stale_local_artifacts_safe",
    "create_optional_supervisor",
    "disable_invalid_or_expired_symbols_safe",
    "generate_code_fix_report",
    "inspect_config_files",
    "is_china_futures_trading_time_beijing",
    "lookup_error_codes",
    "lookup_troubleshooting_guide",
    "probe_ctp_endpoints",
    "read_sanitized_logs",
    "repair_wh6_exe_path_safe",
    "rollback_ai_config_change_safe",
    "sanitize_observer_text",
    "switch_ctp_front_safe",
]
