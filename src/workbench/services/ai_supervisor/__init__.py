"""Optional, non-blocking DeepSeek remediation supervisor package (zero Qt, stdlib-only)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from workbench.services.ai_supervisor.client import DeepSeekClient, LLMClientError, LLMResponse, LLMToolCall
from workbench.services.ai_supervisor.config import (
    AI_VAULT_TARGET,
    DEFAULT_BASE_URL,
    DEFAULT_MODEL,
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
from workbench.services.ai_supervisor.protocol import (
    ALLOWED_TOOL_NAMES,
    MUTATING_TOOLS,
    READ_ONLY_TOOLS,
    WHITELISTED_TOOL_SCHEMAS,
    NullSupervisor,
    RemediationHost,
    RemediationOutcome,
    SupervisorProtocol,
)
from workbench.services.ai_supervisor.supervisor import AISupervisor


def create_optional_supervisor(
    *,
    local_dir: Path,
    host: RemediationHost,
    config: AISupervisorConfig | None = None,
    on_audit: Callable[[str], None] | None = None,
) -> SupervisorProtocol:
    """Safely build an AISupervisor or fall back to NullSupervisor on disabled/error states."""
    try:
        resolved = config or AISupervisorConfigStore(Path(local_dir) / "ai_supervisor.json").load()
        if not resolved.enabled:
            return NullSupervisor()
        return AISupervisor(
            config=resolved,
            host=host,
            local_dir=Path(local_dir),
            on_audit=on_audit,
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
    "DEFAULT_BASE_URL",
    "DEFAULT_MODEL",
    "DeepSeekClient",
    "GuardrailDecision",
    "LLMClientError",
    "LLMResponse",
    "LLMToolCall",
    "MUTATING_TOOLS",
    "NON_RESTARTABLE_ERROR_CODES",
    "NullSupervisor",
    "READ_ONLY_TOOLS",
    "RemediationGuardrails",
    "RemediationHost",
    "RemediationOutcome",
    "SupervisorProtocol",
    "VALID_AI_MODES",
    "WHITELISTED_TOOL_SCHEMAS",
    "create_optional_supervisor",
]
