"""Unit tests for ReconcileCoordinator, old-trade TTL filtering, and cancel recovery."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import unittest

from contracts import AccountSnapshot, Order, OrderStatus, Position, Trade
from strategy_core.execution.order_risk import (
    CANCEL_RECOVERY_PROBE_INTERVAL_SECONDS,
    MAX_CANCEL_ATTEMPTS,
)
from strategy_core.execution.types import CancelStatus, SendState
from strategy_core.runtime.reconcile_coordinator import (
    CANCEL_SEND_POSSIBLE_RECHECK_SECONDS,
    PENDING_TRADES_LOOKUP_WAIT_SECONDS,
    evaluate_cancel_recovery,
    is_pending_uncertain,
    plan_reconciliation,
)
from strategy_core.state.reconcile import reconcile_symbol_state

_BEIJING = timezone(timedelta(hours=8))


def _make_snapshot(
    *,
    positions: list[Position] | None = None,
    orders: list[Order] | None = None,
    trades: list[Trade] | None = None,
    orders_filter_mode: str | None = "ALL",
    trades_complete: bool = True,
    captured_mono: float = 1.0,
) -> AccountSnapshot:
    extra = {
        "source": "wh6_reader",
        "captured_mono": captured_mono,
        "positions_complete": positions is not None,
        "orders_complete": orders is not None,
        "trades_complete": trades_complete,
    }
    if orders_filter_mode is not None:
        extra["orders_filter_mode"] = orders_filter_mode
    return AccountSnapshot(
        captured_at=datetime(2026, 12, 27, 14, 15, 0, tzinfo=_BEIJING).isoformat(),
        positions=positions,
        orders=orders,
        trades=trades,
        extra=extra,
    )


class TestReconcileCoordinator(unittest.TestCase):
    def test_unnumbered_pending_requests_all_scope_and_trades_after_wait(self) -> None:
        now_ts = 1000.0
        states_early = {
            "SHFE.ao2702": {
                "pending_order": {
                    "effect": "REDUCE",
                    "direction": "LONG",
                    "send_state": SendState.SEND_POSSIBLE.value,
                    "status": "UNKNOWN",
                    "submitted_at": now_ts - 1.0,
                }
            }
        }
        plan_early = plan_reconciliation(states_early, now_ts=now_ts)
        self.assertTrue(plan_early.need_orders_all_scope)
        self.assertFalse(plan_early.need_trades_sync)
        self.assertTrue(plan_early.urgent)
        self.assertIn("UNNUMBERED_PENDING", plan_early.reason_tags)

        states_late = {
            "SHFE.ao2702": {
                "pending_order": {
                    "effect": "REDUCE",
                    "direction": "LONG",
                    "send_state": SendState.SEND_POSSIBLE.value,
                    "status": "UNKNOWN",
                    "submitted_at": now_ts - (PENDING_TRADES_LOOKUP_WAIT_SECONDS + 0.5),
                }
            }
        }
        plan_late = plan_reconciliation(states_late, now_ts=now_ts)
        self.assertTrue(plan_late.need_orders_all_scope)
        self.assertTrue(plan_late.need_trades_sync)
        self.assertTrue(plan_late.urgent)
        self.assertIn("UNNUMBERED_PENDING_TRADES_CHECK", plan_late.reason_tags)

    def test_bound_sync_missing_pending_requests_trades_only(self) -> None:
        now_ts = 2000.0
        states = {
            "SHFE.ao2702": {
                "pending_order": {
                    "order_id": "ORD-123",
                    "native_id": "ORD-123",
                    "effect": "REDUCE",
                    "direction": "LONG",
                    "send_state": SendState.NATIVE_SEEN.value,
                    "status": "SUBMITTED",
                    "sync_missing": True,
                    "submitted_at": now_ts - 20.0,
                }
            }
        }
        plan = plan_reconciliation(states, now_ts=now_ts)
        self.assertFalse(plan.need_orders_all_scope)
        self.assertTrue(plan.need_trades_sync)
        self.assertTrue(plan.urgent)
        self.assertIn("BOUND_PENDING_TRADES_CHECK", plan.reason_tags)

    def test_is_pending_uncertain_covers_send_and_cancel(self) -> None:
        self.assertFalse(is_pending_uncertain(None))
        self.assertFalse(is_pending_uncertain({"status": "SUBMITTED", "send_state": "NATIVE_SEEN"}))
        self.assertTrue(is_pending_uncertain({"status": "UNKNOWN"}))
        self.assertTrue(is_pending_uncertain({"send_state": SendState.SEND_POSSIBLE.value}))
        self.assertTrue(is_pending_uncertain({"cancel_status": CancelStatus.SEND_POSSIBLE.value}))
        self.assertTrue(is_pending_uncertain({"cancel_status": CancelStatus.UNKNOWN.value}))

    def test_cancel_recovery_downgrades_stale_send_possible_only_when_alive(self) -> None:
        now_ts = 5000.0
        alive_order = Order(
            order_id="ORD-9",
            contract="SHFE.ao2702",
            side="SELL",
            offset="CLOSE_TODAY",
            quantity=1,
            filled_quantity=0,
            price=Decimal("2615"),
            status=OrderStatus.SUBMITTED,
            cancelable_quantity=1,
        )
        pending = {
            "order_id": "ORD-9",
            "cancel_status": CancelStatus.SEND_POSSIBLE.value,
            "cancel_attempts": 1,
            "last_cancel_at": now_ts - 3.0,
        }
        recovered, tag = evaluate_cancel_recovery(pending, acct_order=alive_order, now_ts=now_ts)
        self.assertFalse(recovered)
        self.assertIsNone(tag)
        self.assertEqual(pending["cancel_status"], CancelStatus.SEND_POSSIBLE.value)

        pending["last_cancel_at"] = now_ts - (CANCEL_SEND_POSSIBLE_RECHECK_SECONDS + 1.0)
        recovered2, tag2 = evaluate_cancel_recovery(pending, acct_order=alive_order, now_ts=now_ts)
        self.assertTrue(recovered2)
        self.assertEqual(tag2, "CANCEL_SEND_POSSIBLE_RECOVERED")
        self.assertEqual(pending["cancel_status"], CancelStatus.CALL_RETURNED.value)

        zero_cancel_order = Order(
            order_id="ORD-9",
            contract="SHFE.ao2702",
            side="SELL",
            offset="CLOSE_TODAY",
            quantity=1,
            filled_quantity=0,
            price=Decimal("2615"),
            status=OrderStatus.SUBMITTED,
            cancelable_quantity=0,
        )
        pending["cancel_status"] = CancelStatus.SEND_POSSIBLE.value
        recovered3, _ = evaluate_cancel_recovery(pending, acct_order=zero_cancel_order, now_ts=now_ts)
        self.assertFalse(recovered3)

    def test_cancel_recovery_allows_low_freq_probe_after_max_attempts(self) -> None:
        now_ts = 8000.0
        alive_order = Order(
            order_id="ORD-10",
            contract="SHFE.ao2702",
            side="SELL",
            offset="CLOSE_TODAY",
            quantity=1,
            filled_quantity=0,
            price=Decimal("2615"),
            status=OrderStatus.SUBMITTED,
            cancelable_quantity=1,
        )
        pending = {
            "order_id": "ORD-10",
            "cancel_status": CancelStatus.CALL_RETURNED.value,
            "cancel_attempts": MAX_CANCEL_ATTEMPTS,
            "last_cancel_at": now_ts - 30.0,
        }
        recovered, tag = evaluate_cancel_recovery(pending, acct_order=alive_order, now_ts=now_ts)
        self.assertFalse(recovered)
        self.assertIsNone(tag)

        pending["last_cancel_at"] = now_ts - (CANCEL_RECOVERY_PROBE_INTERVAL_SECONDS + 1.0)
        recovered2, tag2 = evaluate_cancel_recovery(pending, acct_order=alive_order, now_ts=now_ts)
        self.assertTrue(recovered2)
        self.assertEqual(tag2, "CANCEL_RECOVERY_PROBE")


class TestOldTradeTTLFiltering(unittest.TestCase):
    def test_earlier_same_day_close_trade_does_not_block_new_pending_ttl(self) -> None:
        submitted_dt = datetime(2026, 12, 27, 14, 10, 0, tzinfo=_BEIJING)
        earlier_dt = datetime(2026, 12, 27, 11, 5, 0, tzinfo=_BEIJING)
        symbol_state = {
            "trading_day": "2026-12-27",
            "position": {
                "direction": "LONG",
                "actual_qty": 1,
                "target_max_qty": 1,
                "theory": "2620",
                "stop": "6",
                "profit": "17",
            },
            "pending_order": {
                "client_order_id": "cid-new",
                "effect": "REDUCE",
                "direction": "LONG",
                "quantity": 1,
                "original_qty": 1,
                "send_state": SendState.SEND_POSSIBLE.value,
                "status": "UNKNOWN",
                "trading_day": "2026-12-27",
                "submitted_at": submitted_dt.timestamp(),
                "baseline_order_ids": [],
            },
            "fills": [],
        }
        pos = Position(contract="SHFE.ao2702", direction="LONG", total_qty=1, today_qty=1, yesterday_qty=0)
        old_trade = Trade(
            trade_id="REAL-TRD-OLD",
            order_id="",
            contract="SHFE.ao2702",
            side="SELL",
            offset="CLOSE_TODAY",
            quantity=1,
            price=Decimal("2610"),
            traded_at=earlier_dt.isoformat(),
        )
        now_ts = (submitted_dt + timedelta(seconds=12)).timestamp()
        snap1 = _make_snapshot(positions=[pos], orders=[], trades=[old_trade], captured_mono=10.0)
        w1 = reconcile_symbol_state(symbol_state, "SHFE.ao2702", snap1, trading_day="2026-12-27", now_ts=now_ts)
        self.assertFalse(any(w.startswith("PENDING_TRADE_SEEN_BLOCK_TTL") for w in w1))
        self.assertIsNotNone(symbol_state["pending_order"])

        snap2 = _make_snapshot(positions=[pos], orders=[], trades=[old_trade], captured_mono=12.0)
        w2 = reconcile_symbol_state(symbol_state, "SHFE.ao2702", snap2, trading_day="2026-12-27", now_ts=now_ts + 2.0)
        self.assertTrue(any(w.startswith("PENDING_TTL_EXPIRED") for w in w2))
        self.assertIsNone(symbol_state["pending_order"])

    def test_newer_or_bare_time_trade_still_blocks_ttl(self) -> None:
        submitted_dt = datetime(2026, 12, 27, 14, 10, 0, tzinfo=_BEIJING)
        symbol_state = {
            "trading_day": "2026-12-27",
            "position": {
                "direction": "LONG",
                "actual_qty": 1,
                "target_max_qty": 1,
                "theory": "2620",
                "stop": "6",
                "profit": "17",
            },
            "pending_order": {
                "client_order_id": "cid-new",
                "effect": "REDUCE",
                "direction": "LONG",
                "quantity": 1,
                "original_qty": 1,
                "send_state": SendState.SEND_POSSIBLE.value,
                "status": "UNKNOWN",
                "trading_day": "2026-12-27",
                "submitted_at": submitted_dt.timestamp(),
                "baseline_order_ids": [],
            },
            "fills": [],
        }
        pos = Position(contract="SHFE.ao2702", direction="LONG", total_qty=1, today_qty=1, yesterday_qty=0)
        bare_trade = Trade(
            trade_id="REAL-TRD-BARE",
            order_id="",
            contract="SHFE.ao2702",
            side="SELL",
            offset="CLOSE_TODAY",
            quantity=1,
            price=Decimal("2614"),
            traded_at="14:10:02",
        )
        now_ts = (submitted_dt + timedelta(seconds=12)).timestamp()
        snap = _make_snapshot(positions=[pos], orders=[], trades=[bare_trade], captured_mono=20.0)
        warns = reconcile_symbol_state(symbol_state, "SHFE.ao2702", snap, trading_day="2026-12-27", now_ts=now_ts)
        self.assertTrue(any(w.startswith("PENDING_TRADE_SEEN_BLOCK_TTL") for w in warns))
        self.assertIsNotNone(symbol_state["pending_order"])


if __name__ == "__main__":
    unittest.main()
