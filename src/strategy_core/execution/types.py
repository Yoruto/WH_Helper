"""Progressive static typing contracts for core Standalone trading data (M02).

Only defines enums, minimal consumer-oriented ``TypedDict`` views, and
immutable value objects that already have active runtime consumers and match
real temporary Journal / native-fact payloads.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any, TypedDict


class SendState(StrEnum):
    SEND_POSSIBLE = "SEND_POSSIBLE"
    CALL_RETURNED = "CALL_RETURNED"
    NATIVE_SEEN = "NATIVE_SEEN"
    UNKNOWN = "UNKNOWN"
    DEFINITELY_NOT_SENT = "DEFINITELY_NOT_SENT"


class CancelStatus(StrEnum):
    SEND_POSSIBLE = "SEND_POSSIBLE"
    CALL_RETURNED = "CALL_RETURNED"
    UNKNOWN = "UNKNOWN"
    DEFINITELY_NOT_SENT = "DEFINITELY_NOT_SENT"
    NOT_NEEDED = "NOT_NEEDED"


class CancelCapability(StrEnum):
    READY = "READY"
    IN_FLIGHT = "IN_FLIGHT"
    IDENTITY_UNAVAILABLE = "IDENTITY_UNAVAILABLE"
    NO_REMAINING_ORDER = "NO_REMAINING_ORDER"
    FACT_CONFLICT = "FACT_CONFLICT"


class BrokerOrderState(StrEnum):
    NOT_SEEN = "NOT_SEEN"
    ALIVE = "ALIVE"
    FILLED = "FILLED"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"


class ChildOrderRecord(TypedDict, total=False):
    """Minimal consumer contract for persisted child-order dicts read by risk, budget, and native-fact helpers."""

    child_order_id: str
    position_id: str | None
    contract_id: str
    effect: str
    direction: str
    native_offset: str | None
    original_qty: int
    filled_qty: int
    reported_fill_qty: int | None
    limit_price: str
    send_state: SendState | str
    broker_state: BrokerOrderState | str | None
    terminal_confirmed: bool
    terminal_conflict: bool
    native_id: str | None
    local_order_id: str | None
    native_trading_day: str | None
    native_order_time_ns: str | None
    cancel_status: CancelStatus | str | None
    cancel_attempt: int
    cancel_seq: int
    convergence_order: bool
    local_send_rejection: dict[str, Any] | None
    local_cancel_rejection: dict[str, Any] | None
    last_cancel_dispatch: dict[str, Any] | None
    local_ttl_expiry: dict[str, Any] | None
    cross_day_local_expiry: dict[str, Any] | None
