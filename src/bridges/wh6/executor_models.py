"""Data models, operation steps, and exact decimal helpers for WH6Executor."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from enum import Enum
import time
from typing import Any

_ACTION_EXPECTATIONS = {
    'BUY_OPEN': ('买', '开'),
    'SELL_OPEN': ('卖', '开'),
    'SELL_CLOSE': ('卖', '平'),
    'BUY_CLOSE': ('买', '平'),
}


_PRICE_MODE_LABELS = {
    'QUEUE': '排队价',
    'OPPONENT': '对手价',
    'LIMIT_BOARD': '停板价',
    'LAST': '最新价',
    'OVER': '超价',
}


@dataclass(frozen=True)
class OrderIntent:
    contract: str
    action: str  # BUY_OPEN | SELL_OPEN | SELL_CLOSE | BUY_CLOSE
    lots: int
    price_mode: str = 'LIMIT'  # LIMIT | OPPONENT | QUEUE | LAST | OVER | LIMIT_BOARD
    price: str | None = None
    dry_run: bool = False


class OperationStep(str, Enum):
    """Ordered UI operation steps for WH6 Executor self-recovery (S01-S09)."""

    S01_PREPARE = "S01_PREPARE"
    S02_CONTRACT = "S02_CONTRACT"
    S03_QUANTITY = "S03_QUANTITY"
    S04_PRICE = "S04_PRICE"
    S05_ACTION = "S05_ACTION"
    S06_VERIFY = "S06_VERIFY"
    S07_CONFIRM = "S07_CONFIRM"
    S08_SUBMIT = "S08_SUBMIT"
    S09_RECONCILE = "S09_RECONCILE"


class RecoveryAction(str, Enum):
    """Four bounded recovery actions defined by v0.1 bridge-recovery spec."""

    CONTINUE = "CONTINUE"
    RETRY_STEP = "RETRY_STEP"
    RESTART = "RESTART"
    PAUSE_OR_RECONCILE = "PAUSE_OR_RECONCILE"


@dataclass(frozen=True)
class ConfirmDialogFields:
    """Structured fields parsed strictly by label/token from a WH6 confirmation dialog."""

    title: str = ""
    contract: str | None = None
    direction: str | None = None
    offset: str | None = None
    lots: int | None = None
    price_mode: str | None = None
    price_value: Decimal | None = None
    order_id: str | None = None


@dataclass
class OperationContext:
    """Ephemeral per-operation UI recovery context (never persisted directly to StateStore)."""

    operation_id: str
    intent: OrderIntent
    started_at: float
    deadline: float
    reconcile_reserve_seconds: float = 3.0
    step: OperationStep = OperationStep.S01_PREPARE
    pid: int | None = None
    account_hwnd: int | None = None
    account_id: str | None = None
    verified_fields: set[str] = field(default_factory=set)
    baseline: dict[str, Any] | None = None
    send_possible: bool = False
    step_retries: dict[str, int] = field(default_factory=dict)
    full_restarts: int = 0
    events: list[dict[str, Any]] = field(default_factory=list)

    @property
    def prepare_deadline(self) -> float:
        return max(self.started_at, self.deadline - self.reconcile_reserve_seconds)

    def remaining_seconds(self) -> float:
        return max(0.0, self.deadline - time.monotonic())

    def record_event(
        self,
        step: OperationStep,
        action: RecoveryAction,
        *,
        expected: Any = None,
        actual: Any = None,
        result: str = "",
        code: str = "",
    ) -> None:
        self.events.append(
            {
                "operation_id": self.operation_id,
                "step": step.value,
                "action": action.value,
                "expected": expected,
                "actual": actual,
                "step_retries": self.step_retries.get(step.value, 0),
                "full_restarts": self.full_restarts,
                "elapsed_ms": int((time.monotonic() - self.started_at) * 1000),
                "result": result,
                "code": code,
            }
        )


@dataclass(frozen=True)
class ExecutionResult:
    ok: bool
    dry_run: bool
    reason: str
    dialog_texts: list[str]
    contract_readback: str | None = None
    reconciled_status: str | None = None
    filled_quantity: int | None = None
    definitely_not_sent: bool = False
    send_possible: bool = False
    baseline_order_ids: tuple[str, ...] = ()
    diagnostic_events: tuple[dict[str, Any], ...] = ()


def _parse_decimal_exact(raw: str | None) -> Decimal | None:
    if raw is None:
        return None
    cleaned = str(raw).replace(',', '').strip()
    if not cleaned:
        return None
    try:
        val = Decimal(cleaned)
    except InvalidOperation:
        return None
    return val if val.is_finite() else None


def _prices_equal(actual: str | None, expected: str | None) -> bool:
    a = _parse_decimal_exact(actual)
    e = _parse_decimal_exact(expected)
    if a is None or e is None:
        return False
    return a == e

