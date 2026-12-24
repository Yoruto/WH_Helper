"""In-memory MockBridge implementing TradingBridge for offline testing."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import time
from typing import Any, Callable

from contracts import (
    AccountConnectionReport,
    AccountConnectionState,
    AccountSnapshot,
    BridgeError,
    BridgeStatus,
    ExecutionResult,
    Order,
    OrderIntent,
    OrderStatus,
    Position,
    PositionDirection,
    Trade,
    WatchlistSyncResult,
    is_terminal_order_status,
)

_BEIJING = timezone(timedelta(hours=8))


class MockBridge:
    """Deterministic in-memory TradingBridge for offline strategy and UI tests."""

    def __init__(
        self,
        *,
        account_id: str = "MOCK-SIM-001",
        equity: Decimal | str = "1000000",
        available: Decimal | str = "850000",
        risk_ratio: Decimal | str = "0.15",
        auto_fill: bool = True,
        dry_run: bool = False,
        default_fill_price: Decimal | str = "4000",
    ) -> None:
        self.account_id = account_id
        self.equity = Decimal(str(equity))
        self.available = Decimal(str(available))
        self.risk_ratio = Decimal(str(risk_ratio))
        self.auto_fill = auto_fill
        self.dry_run = dry_run
        self.default_fill_price = Decimal(str(default_fill_price))

        self._connected = False
        self._order_seq = 0
        self._trade_seq = 0
        self._current_contract: str | None = None
        self._positions: dict[tuple[str, PositionDirection], Position] = {}
        self._orders: dict[str, Order] = {}
        self._trades: list[Trade] = []
        self._submitted_intents: list[OrderIntent] = []
        self._reject_reason: str | None = None
        self._watchlist: list[str] = []

    @property
    def submitted_intents(self) -> list[OrderIntent]:
        return list(self._submitted_intents)

    def set_next_rejection(self, reason: str | None) -> None:
        """Configure the next submit_order call to be rejected with the given reason."""
        self._reject_reason = reason

    def seed_position(
        self,
        contract: str,
        direction: PositionDirection,
        *,
        today_qty: int = 0,
        yesterday_qty: int = 0,
        avg_price: Decimal | str | None = None,
        available_qty: int | None = None,
        today_available_qty: int | None = None,
        margin: Decimal | str | None = None,
    ) -> None:
        """Seed an initial position directly for test setup."""
        total = today_qty + yesterday_qty
        key = (contract, direction)
        if total <= 0:
            self._positions.pop(key, None)
            return
        self._positions[key] = Position(
            contract=contract,
            direction=direction,
            today_qty=today_qty,
            yesterday_qty=yesterday_qty,
            total_qty=total,
            avg_price=Decimal(str(avg_price)) if avg_price is not None else None,
            available_qty=total if available_qty is None else available_qty,
            today_available_qty=today_qty if today_available_qty is None else today_available_qty,
            margin=Decimal(str(margin)) if margin is not None else None,
        )

    def connect(self) -> BridgeStatus:
        self._connected = True
        return self.get_status()

    def launch_and_login(self) -> BridgeStatus:
        """Simulate launching and logging into the mock terminal."""
        return self.connect()

    def disconnect(self) -> None:
        self._connected = False

    def get_status(self) -> BridgeStatus:
        account_connected = bool(self._connected and (self.account_id or "").strip())
        return BridgeStatus(
            connected=self._connected,
            ready=account_connected,
            bridge_name="mock",
            account_id=self.account_id,
            account_connected=account_connected,
            dry_run=self.dry_run,
            message="MockBridge ready" if account_connected else "MockBridge disconnected",
        )

    def check_account_connection(
        self,
        *,
        snapshot: AccountSnapshot | None = None,
    ) -> AccountConnectionReport:
        """Report whether the mock bridge is connected to a user account."""
        if not self._connected:
            return AccountConnectionReport(
                state=AccountConnectionState.DISCONNECTED,
                account_connected=False,
                trading_ready=False,
                account_id=None,
                process_running=False,
                message="离线模拟 Bridge 未连接",
            )
        acct_id = (self.account_id or "").strip()
        if not acct_id:
            return AccountConnectionReport(
                state=AccountConnectionState.NOT_LOGGED_IN,
                account_connected=False,
                trading_ready=False,
                account_id=None,
                process_running=True,
                message="离线模拟 Bridge 已启动，但未登录用户账户",
            )
        if snapshot is not None:
            funds_ok = (
                snapshot.equity is not None and snapshot.available is not None and snapshot.risk_ratio is not None
            )
            pos_ok = snapshot.positions is not None
            ord_ok = snapshot.orders is not None
        else:
            funds_ok = self.equity is not None and self.available is not None and self.risk_ratio is not None
            pos_ok = True
            ord_ok = True
        if not funds_ok or not pos_ok or not ord_ok:
            return AccountConnectionReport(
                state=AccountConnectionState.PARTIAL,
                account_connected=True,
                trading_ready=False,
                account_id=acct_id,
                process_running=True,
                account_window_open=True,
                account_window_minimized=False,
                funds_readable=funds_ok,
                positions_readable=pos_ok,
                orders_readable=ord_ok,
                message=f"已连接模拟用户账户 {acct_id}，但资金/持仓/委托快照未完整可读",
            )
        return AccountConnectionReport(
            state=AccountConnectionState.CONNECTED,
            account_connected=True,
            trading_ready=True,
            account_id=acct_id,
            process_running=True,
            account_window_open=True,
            account_window_minimized=False,
            funds_readable=True,
            positions_readable=True,
            orders_readable=True,
            message=f"已连接模拟用户账户 {acct_id}",
        )

    def _require_connected(self) -> None:
        if not self._connected:
            raise BridgeError("MockBridge is not connected", code="E_NOT_CONNECTED")

    def get_account(self) -> AccountSnapshot:
        self._require_connected()
        now_mono = time.monotonic()
        prev_mono = float(getattr(self, "_last_captured_mono", 0.0) or 0.0)
        captured_mono = now_mono if now_mono > prev_mono else (prev_mono + 1e-6)
        self._last_captured_mono = captured_mono
        return AccountSnapshot(
            captured_at=datetime.now(_BEIJING).isoformat(),
            equity=self.equity,
            available=self.available,
            risk_ratio=self.risk_ratio,
            margin=self.equity - self.available,
            frozen_margin=Decimal("0"),
            current_contract=self._current_contract,
            positions=self.get_positions(),
            orders=self.get_orders(),
            trades=self.get_trades(),
            extra={
                "source": "mock_bridge",
                "account_id": self.account_id,
                "captured_mono": captured_mono,
                "stale": False,
                "positions_complete": True,
                "orders_complete": True,
                "trades_complete": True,
            },
        )

    def get_positions(self) -> list[Position]:
        self._require_connected()
        result: list[Position] = []
        for pos in self._positions.values():
            reserved_total = 0
            reserved_today = 0
            for o in self._orders.values():
                if o.contract.strip().upper() != pos.contract.strip().upper():
                    continue
                if o.offset == "OPEN" or is_terminal_order_status(o.status):
                    continue
                close_dir: PositionDirection = "LONG" if o.side == "SELL" else "SHORT"
                if close_dir != pos.direction:
                    continue
                rem = max(0, o.quantity - o.filled_quantity - (o.canceled_quantity or 0))
                reserved_total += rem
                if o.offset == "CLOSE_TODAY":
                    reserved_today += rem
            base_avail = pos.total_qty if pos.available_qty is None else pos.available_qty
            base_today_avail = pos.today_qty if pos.today_available_qty is None else pos.today_available_qty
            eff_avail = max(0, min(pos.total_qty, base_avail) - reserved_total)
            eff_today_avail = max(0, min(pos.today_qty, base_today_avail, eff_avail) - reserved_today)
            if eff_avail == pos.available_qty and eff_today_avail == pos.today_available_qty:
                result.append(pos)
            else:
                result.append(
                    Position(
                        contract=pos.contract,
                        direction=pos.direction,
                        today_qty=pos.today_qty,
                        yesterday_qty=pos.yesterday_qty,
                        total_qty=pos.total_qty,
                        avg_price=pos.avg_price,
                        available_qty=eff_avail,
                        today_available_qty=eff_today_avail,
                        margin=pos.margin,
                    )
                )
        return result

    def get_orders(self) -> list[Order]:
        self._require_connected()
        return list(self._orders.values())

    def get_trades(self) -> list[Trade]:
        self._require_connected()
        return list(self._trades)

    def submit_order(
        self,
        intent: OrderIntent,
        *,
        before_send_boundary: Callable[[dict[str, Any]], None] | None = None,
        check_execution_allowed: Callable[[], tuple[bool, str]] | None = None,
    ) -> ExecutionResult:
        self._require_connected()
        self._current_contract = intent.contract

        if intent.quantity <= 0:
            self._submitted_intents.append(intent)
            return ExecutionResult(
                ok=False,
                status=OrderStatus.REJECTED,
                reason="INVALID_QUANTITY",
                client_order_id=intent.client_order_id,
                contract=intent.contract,
                raw_details={"definitely_not_sent": True, "send_possible": False},
            )

        if intent.price_type == "LIMIT" and intent.price is None:
            self._submitted_intents.append(intent)
            return ExecutionResult(
                ok=False,
                status=OrderStatus.REJECTED,
                reason="LIMIT_PRICE_REQUIRED",
                client_order_id=intent.client_order_id,
                contract=intent.contract,
                raw_details={"definitely_not_sent": True, "send_possible": False},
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

        if self.dry_run:
            self._submitted_intents.append(intent)
            return ExecutionResult(
                ok=True,
                status=OrderStatus.DRY_RUN,
                reason="DRY_RUN_CANCELLED",
                client_order_id=intent.client_order_id,
                contract=intent.contract,
                raw_details={
                    "dry_run": True,
                    "diagnostic_only": True,
                    "definitely_not_sent": True,
                    "send_possible": False,
                },
            )

        if before_send_boundary is not None:
            before_send_boundary({"known_ids": list(self._orders.keys()), "unassigned_counts": {}})

        self._submitted_intents.append(intent)

        if self._reject_reason is not None:
            reason = self._reject_reason
            self._reject_reason = None
            return ExecutionResult(
                ok=False,
                status=OrderStatus.REJECTED,
                reason=reason,
                client_order_id=intent.client_order_id,
                contract=intent.contract,
                raw_details={"send_possible": True},
            )

        self._order_seq += 1
        order_id = f"MOCK-ORD-{self._order_seq:06d}"
        price_dec = Decimal(intent.price) if intent.price is not None else self.default_fill_price
        now_iso = datetime.now(_BEIJING).isoformat()

        order = Order(
            order_id=order_id,
            client_order_id=intent.client_order_id or None,
            contract=intent.contract,
            side=intent.side,
            offset=intent.offset,
            quantity=intent.quantity,
            filled_quantity=0,
            price=price_dec,
            price_type=intent.price_type,
            status=OrderStatus.SUBMITTED,
            submitted_at=now_iso,
            raw_status="已报",
            canceled_quantity=0,
            cancelable_quantity=intent.quantity,
        )
        self._orders[order_id] = order

        if self.auto_fill:
            self.fill_order(order_id, fill_qty=intent.quantity, fill_price=price_dec)
            updated = self._orders[order_id]
            return ExecutionResult(
                ok=True,
                status=updated.status,
                reason="FILLED",
                order_id=order_id,
                client_order_id=intent.client_order_id,
                contract=intent.contract,
            )

        return ExecutionResult(
            ok=True,
            status=OrderStatus.SUBMITTED,
            reason="SUBMITTED",
            order_id=order_id,
            client_order_id=intent.client_order_id,
            contract=intent.contract,
        )

    def fill_order(
        self,
        order_id: str,
        *,
        fill_qty: int | None = None,
        fill_price: Decimal | str | None = None,
    ) -> Order:
        """Simulate a fill (partial or full) on an existing resting mock order."""
        order = self._orders.get(order_id)
        if order is None:
            raise BridgeError(f"Unknown order_id: {order_id}", code="E_ORDER_NOT_FOUND")
        if is_terminal_order_status(order.status):
            raise BridgeError(f"Order {order_id} is already terminal: {order.status}", code="E_ORDER_TERMINAL")

        remaining = order.quantity - order.filled_quantity
        qty = remaining if fill_qty is None else min(fill_qty, remaining)
        if qty <= 0:
            raise BridgeError("fill_qty must be positive", code="E_INVALID_FILL")

        price = Decimal(str(fill_price)) if fill_price is not None else (order.price or self.default_fill_price)
        new_filled = order.filled_quantity + qty
        new_status = OrderStatus.FILLED if new_filled >= order.quantity else OrderStatus.PARTIAL
        raw_status = "全成" if new_status == OrderStatus.FILLED else "部成"

        updated = Order(
            order_id=order.order_id,
            client_order_id=order.client_order_id,
            contract=order.contract,
            side=order.side,
            offset=order.offset,
            quantity=order.quantity,
            filled_quantity=new_filled,
            price=order.price,
            price_type=order.price_type,
            status=new_status,
            submitted_at=order.submitted_at,
            raw_status=raw_status,
            canceled_quantity=order.canceled_quantity or 0,
            cancelable_quantity=max(0, order.quantity - new_filled - (order.canceled_quantity or 0)),
        )
        self._orders[order_id] = updated

        self._trade_seq += 1
        self._trades.append(
            Trade(
                trade_id=f"MOCK-TRD-{self._trade_seq:06d}",
                order_id=order.order_id,
                contract=order.contract,
                side=order.side,
                offset=order.offset,
                quantity=qty,
                price=price,
                traded_at=datetime.now(_BEIJING).isoformat(),
            )
        )
        self._apply_position_fill(order.contract, order.side, order.offset, qty, price)
        return updated

    def _apply_position_fill(
        self,
        contract: str,
        side: str,
        offset: str,
        qty: int,
        price: Decimal,
    ) -> None:
        if offset == "OPEN":
            direction: PositionDirection = "LONG" if side == "BUY" else "SHORT"
            key = (contract, direction)
            prev = self._positions.get(key)
            if prev is None:
                self._positions[key] = Position(
                    contract=contract,
                    direction=direction,
                    today_qty=qty,
                    yesterday_qty=0,
                    total_qty=qty,
                    avg_price=price,
                    available_qty=qty,
                    today_available_qty=qty,
                )
            else:
                new_today = prev.today_qty + qty
                new_total = prev.total_qty + qty
                self._positions[key] = Position(
                    contract=contract,
                    direction=direction,
                    today_qty=new_today,
                    yesterday_qty=prev.yesterday_qty,
                    total_qty=new_total,
                    avg_price=price,
                    available_qty=new_total,
                    today_available_qty=new_today,
                    margin=prev.margin,
                )
            return

        # Close reduces the opposite position side
        close_dir: PositionDirection = "LONG" if side == "SELL" else "SHORT"
        key = (contract, close_dir)
        prev = self._positions.get(key)
        if prev is None:
            return
        today = prev.today_qty
        yesterday = prev.yesterday_qty
        if offset == "CLOSE_TODAY":
            today = max(0, today - qty)
        elif offset == "CLOSE_YESTERDAY":
            yesterday = max(0, yesterday - qty)
        else:
            take_yest = min(yesterday, qty)
            yesterday -= take_yest
            rem = qty - take_yest
            today = max(0, today - rem)

        total = today + yesterday
        if total <= 0:
            self._positions.pop(key, None)
        else:
            self._positions[key] = Position(
                contract=contract,
                direction=close_dir,
                today_qty=today,
                yesterday_qty=yesterday,
                total_qty=total,
                avg_price=prev.avg_price,
                available_qty=total,
                today_available_qty=today,
                margin=prev.margin,
            )

    def cancel_order(
        self,
        order_id: str,
        *,
        before_cancel_boundary: Callable[[], None] | None = None,
        check_execution_allowed: Callable[[], tuple[bool, str]] | None = None,
    ) -> ExecutionResult:
        self._require_connected()
        order = self._orders.get(order_id)
        if order is None:
            return ExecutionResult(
                ok=False,
                status=OrderStatus.REJECTED,
                reason="ORDER_NOT_FOUND",
                order_id=order_id,
                raw_details={"definitely_not_sent": True, "send_possible": False},
            )
        if is_terminal_order_status(order.status):
            return ExecutionResult(
                ok=False,
                status=order.status,
                reason="ALREADY_TERMINAL",
                order_id=order_id,
                client_order_id=order.client_order_id,
                contract=order.contract,
                raw_details={
                    "definitely_not_sent": True,
                    "send_possible": False,
                    "filled_quantity": order.filled_quantity,
                },
            )
        if check_execution_allowed is not None:
            allowed, deny_reason = check_execution_allowed()
            if not allowed:
                return ExecutionResult(
                    ok=False,
                    status=OrderStatus.REJECTED,
                    reason=f"INTENT_EXPIRED:{deny_reason}",
                    order_id=order_id,
                    client_order_id=order.client_order_id,
                    contract=order.contract,
                    raw_details={
                        "definitely_not_sent": True,
                        "send_possible": False,
                        "error_code": "E_INTENT_EXPIRED",
                    },
                )
        if self.dry_run:
            return ExecutionResult(
                ok=True,
                status=OrderStatus.DRY_RUN,
                reason="DRY_RUN_CANCELLED",
                order_id=order_id,
                client_order_id=order.client_order_id,
                contract=order.contract,
                raw_details={
                    "dry_run": True,
                    "diagnostic_only": True,
                    "definitely_not_sent": True,
                    "send_possible": False,
                },
            )
        if before_cancel_boundary is not None:
            before_cancel_boundary()
        canceled = Order(
            order_id=order.order_id,
            client_order_id=order.client_order_id,
            contract=order.contract,
            side=order.side,
            offset=order.offset,
            quantity=order.quantity,
            filled_quantity=order.filled_quantity,
            price=order.price,
            price_type=order.price_type,
            status=OrderStatus.CANCELED,
            submitted_at=order.submitted_at,
            raw_status="已撤",
            canceled_quantity=max(0, order.quantity - order.filled_quantity),
            cancelable_quantity=0,
        )
        self._orders[order_id] = canceled
        return ExecutionResult(
            ok=True,
            status=OrderStatus.CANCELED,
            reason="CANCELED",
            order_id=order_id,
            client_order_id=order.client_order_id,
            contract=order.contract,
        )

    def get_watchlist(self) -> list[str]:
        self._require_connected()
        return list(self._watchlist)

    def sync_watchlist(self, contracts: list[str]) -> WatchlistSyncResult:
        self._require_connected()
        added: list[str] = []
        skipped: list[str] = []
        for c in contracts:
            if c in self._watchlist:
                skipped.append(c)
            else:
                self._watchlist.append(c)
                added.append(c)
        return WatchlistSyncResult(
            ok=True,
            added=added,
            skipped=skipped,
            message=f"Mock watchlist synced: added={len(added)}, skipped={len(skipped)}",
        )
