"""WenHua 6 (WH6) trading terminal bridge."""

from bridges.wh6.bridge import (
    WH6Bridge,
    intent_to_wh6_action,
    map_wh6_order_status,
    normalize_wh6_orders,
    normalize_wh6_positions,
    normalize_wh6_trades,
)

from bridges.wh6.recovery import RecoveryConfig, RecoveryState, WH6RecoveryManager
from bridges.wh6.watchdog import WH6Watchdog

__all__ = [
    "RecoveryConfig",
    "RecoveryState",
    "WH6Bridge",
    "WH6RecoveryManager",
    "WH6Watchdog",
    "intent_to_wh6_action",
    "map_wh6_order_status",
    "normalize_wh6_orders",
    "normalize_wh6_positions",
    "normalize_wh6_trades",
]
