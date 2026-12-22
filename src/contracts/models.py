"""Unified data models shared between Strategy Core, Bridges, and Workbench."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Any, Literal, Sequence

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
    DRY_RUN = "DRY_RUN"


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


class AccountConnectionState(str, Enum):
    """Fine-grained status of whether a bridge is connected to a user trading account."""

    CONNECTED = "CONNECTED"
    PARTIAL = "PARTIAL"
    NOT_LOGGED_IN = "NOT_LOGGED_IN"
    ACCOUNT_MISMATCH = "ACCOUNT_MISMATCH"
    DISCONNECTED = "DISCONNECTED"
    UNHEALTHY = "UNHEALTHY"


@dataclass(frozen=True)
class AccountConnectionReport:
    """Structured check result indicating whether a user trading account is connected."""

    state: AccountConnectionState
    account_connected: bool
    trading_ready: bool
    account_id: str | None = None
    expected_account: str | None = None
    process_running: bool = False
    account_window_open: bool = False
    account_window_minimized: bool = False
    funds_readable: bool = False
    positions_readable: bool = False
    orders_readable: bool = False
    message: str = ""
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class BridgeStatus:
    """Connection and readiness status of a trading bridge."""

    connected: bool
    ready: bool
    bridge_name: str
    account_id: str | None = None
    account_connected: bool = False
    dry_run: bool = False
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
    available_qty: int | None = None
    today_available_qty: int | None = None
    margin: Decimal | None = None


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
    canceled_quantity: int | None = None
    cancelable_quantity: int | None = None
    filled_quantity_known: bool = True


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
    close_profit_by_trade: Decimal | None = None
    close_profit_by_mark: Decimal | None = None
    commission: Decimal | None = None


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


def _fmt_dec(val: Decimal) -> str:
    norm = val.normalize()
    text = format(norm, "f")
    return "0" if text in {"-0", "-0.0"} else text


def summarize_broker_trade_pnl(
    trades: Sequence[Trade] | None,
    *,
    contract_id: str | None = None,
) -> dict[str, Any]:
    """Summarize actual broker realized close PnL and commission independently from strategy point stats.

    Deduplicates trades by stable ``trade_id`` (e.g. WH6 2412 ``主场号``). Only counts missing close PnL
    for closing trades (``offset != 'OPEN'``), because opening fills naturally carry empty close PnL.
    """
    if trades is None:
        return {
            "available": False,
            "trade_count": 0,
            "close_trade_count": 0,
            "close_profit_by_trade": None,
            "close_profit_by_mark": None,
            "commission": None,
            "net_realized_pnl": None,
            "missing_close_pnl_count": 0,
            "missing_commission_count": 0,
        }

    target = contract_id.strip().upper() if contract_id else None
    seen_ids: set[str] = set()
    trade_count = 0
    close_trade_count = 0
    sum_by_trade = Decimal("0")
    sum_by_mark = Decimal("0")
    sum_commission = Decimal("0")
    seen_by_trade = 0
    seen_by_mark = 0
    seen_commission = 0
    missing_close_pnl = 0
    missing_commission = 0

    for trd in trades:
        if target is not None and trd.contract.strip().upper() != target:
            continue
        tid = (trd.trade_id or "").strip()
        if tid and not tid.startswith("wh6-trd-"):
            if tid in seen_ids:
                continue
            seen_ids.add(tid)
        trade_count += 1
        if trd.commission is not None:
            sum_commission += trd.commission
            seen_commission += 1
        else:
            missing_commission += 1

        if trd.offset != "OPEN":
            close_trade_count += 1
            if trd.close_profit_by_trade is not None:
                sum_by_trade += trd.close_profit_by_trade
                seen_by_trade += 1
            else:
                missing_close_pnl += 1
            if trd.close_profit_by_mark is not None:
                sum_by_mark += trd.close_profit_by_mark
                seen_by_mark += 1

    if close_trade_count == 0:
        pnl_by_trade_dec: Decimal | None = Decimal("0")
        pnl_by_mark_dec: Decimal | None = Decimal("0")
    else:
        pnl_by_trade_dec = sum_by_trade if seen_by_trade == close_trade_count else None
        pnl_by_mark_dec = sum_by_mark if seen_by_mark == close_trade_count else None

    if trade_count == 0:
        comm_dec: Decimal | None = Decimal("0")
    else:
        comm_dec = sum_commission if seen_commission == trade_count else None

    net_dec: Decimal | None = (
        pnl_by_trade_dec - comm_dec if (pnl_by_trade_dec is not None and comm_dec is not None) else None
    )
    return {
        "available": True,
        "trade_count": trade_count,
        "close_trade_count": close_trade_count,
        "close_profit_by_trade": _fmt_dec(pnl_by_trade_dec) if pnl_by_trade_dec is not None else None,
        "close_profit_by_mark": _fmt_dec(pnl_by_mark_dec) if pnl_by_mark_dec is not None else None,
        "commission": _fmt_dec(comm_dec) if comm_dec is not None else None,
        "net_realized_pnl": _fmt_dec(net_dec) if net_dec is not None else None,
        "missing_close_pnl_count": missing_close_pnl,
        "missing_commission_count": missing_commission,
    }
