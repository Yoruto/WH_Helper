"""Unified data models shared between Strategy Core, Bridges, and Workbench."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Any, Literal

Side = Literal["BUY", "SELL"]
Offset = Literal["OPEN", "CLOSE", "CLOSE_TODAY", "CLOSE_YESTERDAY"]
PositionDirection = Literal["LONG", "SHORT"]
PriceType = Literal["LIMIT", "OPPONENT", "QUEUE", "LAST", "OVER", "LIMIT_BOARD"]


class OrderStatus(str, Enum):
    """Normalized order lifecycle status across all trading bridges."""

    SUBMITTED = "SUBMITTED"
    PARTIAL = "PARTIAL"
    FILLED = "FILLED"
    CANCELED = "CANCELED"
    REJECTED = "REJECTED"
    UNKNOWN = "UNKNOWN"


TERMINAL_ORDER_STATUSES: frozenset[OrderStatus] = frozenset(
    {
        OrderStatus.FILLED,
        OrderStatus.CANCELED,
        OrderStatus.REJECTED,
    }
)


def is_terminal_order_status(status: OrderStatus | str) -> bool:
    """Return True when an order status represents a confirmed terminal state."""
    try:
        normalized = status if isinstance(status, OrderStatus) else OrderStatus(status)
    except ValueError:
        return False
    return normalized in TERMINAL_ORDER_STATUSES


@dataclass(frozen=True)
class BridgeStatus:
    """Connection and readiness status of a trading bridge."""

    connected: bool
    ready: bool
    bridge_name: str
    account_id: str | None = None
    dry_run: bool = True
    message: str = ""
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Position:
    """Normalized actual position held on a trading terminal."""

    contract: str
    direction: PositionDirection
    today_qty: int
    yesterday_qty: int
    total_qty: int
    avg_price: Decimal | None = None


@dataclass(frozen=True)
class Order:
    """Normalized actual order record on a trading terminal."""

    order_id: str
    contract: str
    side: Side
    offset: Offset
    quantity: int
    filled_quantity: int
    status: OrderStatus
    client_order_id: str | None = None
    price: Decimal | None = None
    price_type: PriceType = "LIMIT"
    submitted_at: str | None = None
    raw_status: str | None = None


@dataclass(frozen=True)
class Trade:
    """Normalized actual trade fill record on a trading terminal."""

    trade_id: str
    order_id: str
    contract: str
    side: Side
    offset: Offset
    quantity: int
    price: Decimal
    traded_at: str | None = None


@dataclass(frozen=True)
class AccountSnapshot:
    """Normalized account funds, positions, orders, and trades snapshot."""

    captured_at: str
    equity: Decimal | None = None
    available: Decimal | None = None
    risk_ratio: Decimal | None = None
    margin: Decimal | None = None
    frozen_margin: Decimal | None = None
    current_contract: str | None = None
    positions: list[Position] | None = None
    orders: list[Order] | None = None
    trades: list[Trade] | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class OrderIntent:
    """Standardized trading instruction emitted by Strategy Core."""

    contract: str
    side: Side
    offset: Offset
    quantity: int
    price_type: PriceType = "LIMIT"
    price: str | None = None
    client_order_id: str = ""


@dataclass(frozen=True)
class ExecutionResult:
    """Standardized result returned by a bridge for order submission or cancellation."""

    ok: bool
    status: OrderStatus
    reason: str
    order_id: str | None = None
    client_order_id: str | None = None
    contract: str | None = None
    raw_details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class WatchlistSyncResult:
    """Result of syncing strategy contracts into a terminal's watchlist."""

    ok: bool
    added: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)
    message: str = ""
