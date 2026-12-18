"""Structured result models for Workbench services (zero Qt dependencies)."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from contracts import AccountConnectionReport, AccountSnapshot, BridgeStatus


class ActionLevel(str, Enum):
    INFO = "info"
    WARN = "warn"
    ERROR = "error"


@dataclass(frozen=True)
class ActionResult:
    """Outcome returned by a workbench service command without coupling to Qt dialogs."""

    ok: bool
    message: str = ""
    level: ActionLevel = ActionLevel.INFO
    title: str = ""
    data: Any = None
    event_contract: str | None = None
    event_text: str | None = None
    log_line: str | None = None


class StartGateAction(str, Enum):
    ALLOW = "ALLOW"
    CONFIRM_PARTIAL = "CONFIRM_PARTIAL"
    BLOCK = "BLOCK"


@dataclass(frozen=True)
class StartGateDecision:
    """Result of checking whether the strategy engine is allowed to start."""

    action: StartGateAction
    report: AccountConnectionReport
    title: str = ""
    message: str = ""
    log_line: str = ""
    event_text: str = ""


@dataclass(frozen=True)
class AccountRefreshOutcome:
    """Result of synchronous or background account snapshot refresh."""

    ok: bool
    status: BridgeStatus
    report: AccountConnectionReport
    snapshot: AccountSnapshot | None = None
    error: str | None = None
    skipped: bool = False


@dataclass(frozen=True)
class ShutdownResult:
    """Result of attempting a safe workbench shutdown."""

    completed: bool
    pending_parts: tuple[str, ...] = field(default_factory=tuple)
    message: str = ""
