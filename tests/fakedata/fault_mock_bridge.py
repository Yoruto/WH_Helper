"""Controllable fault-injecting MockBridge for WH_Helper fakedata replay tests."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from bridges.mock import MockBridge
from contracts import (
    AccountSnapshot,
    BridgeError,
    ExecutionResult,
    Order,
    OrderIntent,
    OrderStatus,
    PositionDirection,
    Trade,
)


class FaultMockBridge(MockBridge):
    """Extends MockBridge with deterministic read/send/reconcile fault injection."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.read_timeout_remaining = 0
        self.read_timeout_count = 0
        self.pre_send_fail_remaining = 0
        self.ack_loss_remaining = 0
        self.delayed_orders: list[tuple[int, Order]] = []
        self.delayed_trades: list[tuple[int, Trade]] = []
        self.partial_fill_qty: int | None = None
        self.poll_count = 0
        # Independent 2410/2411/2412 snapshot lag queues to simulate WH6 async UIA table refresh.
        self._pos_lag_remaining = 0
        self._pos_lag_snapshot: list[Any] | None = None
        self._ord_lag_remaining = 0
        self._ord_lag_snapshot: list[Order] | None = None
        self._trd_lag_remaining = 0
        self._trd_lag_snapshot: list[Trade] | None = None

    def freeze_positions_for_polls(self, polls: int, positions_override: list[Any] | None = None) -> None:
        """Keep account.positions stuck on the current (or overridden) snapshot for ``polls`` reads."""
        self._pos_lag_remaining = max(0, int(polls))
        base = super().get_positions() if positions_override is None else list(positions_override)
        self._pos_lag_snapshot = base

    def freeze_orders_for_polls(self, polls: int, orders_override: list[Order] | None = None) -> None:
        """Keep account.orders stuck on the current (or overridden) snapshot for ``polls`` reads."""
        self._ord_lag_remaining = max(0, int(polls))
        base = super().get_orders() if orders_override is None else list(orders_override)
        self._ord_lag_snapshot = base

    def freeze_trades_for_polls(self, polls: int, trades_override: list[Trade] | None = None) -> None:
        """Keep account.trades stuck on the current (or overridden) snapshot for ``polls`` reads."""
        self._trd_lag_remaining = max(0, int(polls))
        base = super().get_trades() if trades_override is None else list(trades_override)
        self._trd_lag_snapshot = base

    def clear_table_freezes(self) -> None:
        """Release all simulated 2410/2411/2412 refresh lags immediately."""
        self._pos_lag_remaining = 0
        self._pos_lag_snapshot = None
        self._ord_lag_remaining = 0
        self._ord_lag_snapshot = None
        self._trd_lag_remaining = 0
        self._trd_lag_snapshot = None

    def inject_read_timeouts(self, count: int) -> None:
        self.read_timeout_remaining += max(0, count)

    def inject_pre_send_failures(self, count: int) -> None:
        self.pre_send_fail_remaining += max(0, count)

    def inject_ack_loss(self, count: int) -> None:
        self.ack_loss_remaining += max(0, count)

    def schedule_delayed_order(self, after_polls: int, order: Order) -> None:
        self.delayed_orders.append((self.poll_count + max(0, after_polls), order))

    def schedule_delayed_trade(self, after_polls: int, trade: Trade) -> None:
        self.delayed_trades.append((self.poll_count + max(0, after_polls), trade))

    def _flush_delayed(self) -> None:
        ready_orders = [o for due, o in self.delayed_orders if due <= self.poll_count]
        self.delayed_orders = [(due, o) for due, o in self.delayed_orders if due > self.poll_count]
        for order in ready_orders:
            self._orders[order.order_id] = order

        ready_trades = [t for due, t in self.delayed_trades if due <= self.poll_count]
        self.delayed_trades = [(due, t) for due, t in self.delayed_trades if due > self.poll_count]
        for trade in ready_trades:
            self._trades.append(trade)
            if trade.offset == "OPEN":
                pos_dir = "LONG" if trade.side == "BUY" else "SHORT"
                key = (trade.contract, pos_dir)
                existing = self._positions.get(key)
                if existing is None:
                    self.seed_position(
                        trade.contract,
                        pos_dir,
                        today_qty=trade.quantity,
                        avg_price=trade.price,
                    )
                else:
                    self.seed_position(
                        trade.contract,
                        pos_dir,
                        today_qty=existing.today_qty + trade.quantity,
                        yesterday_qty=existing.yesterday_qty,
                        avg_price=trade.price,
                    )

    def get_account(self) -> AccountSnapshot:
        self.poll_count += 1
        if self.read_timeout_remaining > 0:
            self.read_timeout_remaining -= 1
            self.read_timeout_count += 1
            raise BridgeError(
                "模拟只读账户查询超时",
                code="E_READ_TIMEOUT",
                send_possible=False,
            )
        self._flush_delayed()
        snap = super().get_account()
        positions = snap.positions
        orders = snap.orders
        trades = snap.trades
        if self._pos_lag_remaining > 0 and self._pos_lag_snapshot is not None:
            positions = list(self._pos_lag_snapshot)
            self._pos_lag_remaining -= 1
            if self._pos_lag_remaining == 0:
                self._pos_lag_snapshot = None
        if self._ord_lag_remaining > 0 and self._ord_lag_snapshot is not None:
            orders = list(self._ord_lag_snapshot)
            self._ord_lag_remaining -= 1
            if self._ord_lag_remaining == 0:
                self._ord_lag_snapshot = None
        if self._trd_lag_remaining > 0 and self._trd_lag_snapshot is not None:
            trades = list(self._trd_lag_snapshot)
            self._trd_lag_remaining -= 1
            if self._trd_lag_remaining == 0:
                self._trd_lag_snapshot = None
        if positions is not snap.positions or orders is not snap.orders or trades is not snap.trades:
            extra = dict(snap.extra) if isinstance(snap.extra, dict) else {}
            extra["simulated_table_lag"] = True
            return AccountSnapshot(
                captured_at=snap.captured_at,
                equity=snap.equity,
                available=snap.available,
                risk_ratio=snap.risk_ratio,
                margin=snap.margin,
                frozen_margin=snap.frozen_margin,
                current_contract=snap.current_contract,
                positions=positions,
                orders=orders,
                trades=trades,
                extra=extra,
            )
        return snap

    def submit_order(
        self,
        intent: OrderIntent,
        *,
        before_send_boundary=None,
        check_execution_allowed=None,
    ) -> ExecutionResult:
        if self.pre_send_fail_remaining > 0:
            self.pre_send_fail_remaining -= 1
            raise BridgeError(
                "模拟发送前准备失败（明确未越过发送边界）",
                code="E_PRE_SEND_FAILED",
                send_possible=False,
            )

        if check_execution_allowed is not None:
            allowed, deny_reason = check_execution_allowed()
            if not allowed:
                return ExecutionResult(
                    ok=False,
                    status=OrderStatus.REJECTED,
                    reason=f"INTENT_EXPIRED:{deny_reason}",
                    client_order_id=intent.client_order_id,
                    contract=intent.contract,
                    raw_details={
                        "definitely_not_sent": True,
                        "send_possible": False,
                        "error_code": "E_INTENT_EXPIRED",
                    },
                )

        if self.ack_loss_remaining > 0:
            self.ack_loss_remaining -= 1
            if before_send_boundary is not None:
                before_send_boundary({"known_ids": list(self._orders.keys()), "unassigned_counts": {}})
            self._submitted_intents.append(intent)
            return ExecutionResult(
                ok=False,
                status=OrderStatus.UNKNOWN,
                reason="模拟发送后回报丢失（可能已发送）",
                order_id=None,
                client_order_id=intent.client_order_id,
                contract=intent.contract,
                raw_details={"fault": "ack_loss", "send_possible": True},
            )

        if self.partial_fill_qty is not None and 0 < self.partial_fill_qty < intent.quantity:
            if before_send_boundary is not None:
                before_send_boundary({"known_ids": list(self._orders.keys()), "unassigned_counts": {}})
            self._submitted_intents.append(intent)
            self._order_seq += 1
            oid = f"MOCK-PF-{self._order_seq}"
            fill_q = self.partial_fill_qty
            self.partial_fill_qty = None
            price = Decimal(str(intent.price)) if intent.price is not None else self.default_fill_price
            order = Order(
                order_id=oid,
                contract=intent.contract,
                side=intent.side,
                offset=intent.offset,
                quantity=intent.quantity,
                filled_quantity=fill_q,
                status=OrderStatus.PARTIAL,
                client_order_id=intent.client_order_id,
                price=price,
            )
            self._orders[oid] = order
            self._trade_seq += 1
            self._trades.append(
                Trade(
                    trade_id=f"MOCK-TRD-{self._trade_seq}",
                    order_id=oid,
                    contract=intent.contract,
                    side=intent.side,
                    offset=intent.offset,
                    quantity=fill_q,
                    price=price,
                )
            )
            if intent.offset == "OPEN":
                pos_dir = "LONG" if intent.side == "BUY" else "SHORT"
                self.seed_position(intent.contract, pos_dir, today_qty=fill_q, avg_price=price)
            return ExecutionResult(
                ok=True,
                status=OrderStatus.PARTIAL,
                reason=f"部分成交 {fill_q}/{intent.quantity}",
                order_id=oid,
                client_order_id=intent.client_order_id,
                contract=intent.contract,
                raw_details={"send_possible": True},
            )

        return super().submit_order(
            intent,
            before_send_boundary=before_send_boundary,
            check_execution_allowed=check_execution_allowed,
        )

    def inject_order(self, order: Order) -> None:
        self._orders[order.order_id] = order

    def seed_unknown_pending_in_store(self, state_store_obj: Any, contract: str, client_id: str) -> None:
        """Helper intentionally unused by production; tests use StateStore directly."""
        _ = (state_store_obj, contract, client_id)
