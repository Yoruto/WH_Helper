"""Unified TradingBridge protocol and bridge exception type."""

from __future__ import annotations

from typing import Any, Callable, Protocol, runtime_checkable

from contracts.models import (
    AccountSnapshot,
    BridgeStatus,
    ExecutionResult,
    Order,
    OrderIntent,
    Position,
    Trade,
    WatchlistSyncResult,
)


CheckExecutionAllowed = Callable[[], tuple[bool, str]]
BeforeSendBoundary = Callable[[dict[str, Any]], None]
BeforeCancelBoundary = Callable[[], None]


class BridgeError(RuntimeError):
    """Error raised when a bridge cannot safely connect or execute an operation."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "E_BRIDGE",
        send_possible: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.send_possible = send_possible


@runtime_checkable
class TradingBridge(Protocol):
    """Minimal unified contract between Strategy Core / Workbench and trading terminals."""

    def connect(self) -> BridgeStatus:
        """Bind or connect to the underlying trading terminal."""
        ...

    def disconnect(self) -> bool | None:
        """Release resources held by the bridge (may return False if still busy)."""
        ...

    def get_status(self) -> BridgeStatus:
        """Return current connection and readiness state."""
        ...

    def get_account(self) -> AccountSnapshot:
        """Return a normalized snapshot of account funds, positions, orders, and trades."""
        ...

    def get_positions(self) -> list[Position]:
        """Return normalized open positions."""
        ...

    def get_orders(self) -> list[Order]:
        """Return normalized active/known orders."""
        ...

    def get_trades(self) -> list[Trade]:
        """Return normalized trade fills."""
        ...

    def submit_order(
        self,
        intent: OrderIntent,
        *,
        before_send_boundary: BeforeSendBoundary | None = None,
        check_execution_allowed: CheckExecutionAllowed | None = None,
    ) -> ExecutionResult:
        """Execute a standardized order intent on the target terminal."""
        ...

    def cancel_order(
        self,
        order_id: str,
        *,
        before_cancel_boundary: BeforeCancelBoundary | None = None,
        check_execution_allowed: CheckExecutionAllowed | None = None,
    ) -> ExecutionResult:
        """Cancel an existing order identified by its bridge order_id."""
        ...


@runtime_checkable
class WatchlistBridge(Protocol):
    """Optional extension protocol for bridges that support syncing terminal watchlists."""

    def get_watchlist(self) -> list[str]:
        """Return contracts currently in the terminal watchlist."""
        ...

    def sync_watchlist(self, contracts: list[str]) -> WatchlistSyncResult:
        """Add or synchronize the given canonical contracts to the terminal watchlist."""
        ...


@runtime_checkable
class LaunchableBridge(Protocol):
    """Optional extension protocol for bridges that can launch and log into their terminal."""

    def launch_and_login(self) -> BridgeStatus:
        """Launch the target trading terminal if needed and log in automatically."""
        ...
