"""Unit tests for contracts and MockBridge."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from bridges.mock import MockBridge
from contracts import (
    BridgeError,
    OrderIntent,
    OrderStatus,
    TradingBridge,
    is_terminal_order_status,
)


class MockBridgeTests(unittest.TestCase):
    def test_protocol_and_connection_guard(self) -> None:
        bridge = MockBridge()
        self.assertIsInstance(bridge, TradingBridge)
        self.assertFalse(bridge.get_status().connected)
        with self.assertRaises(BridgeError):
            bridge.get_account()

        status = bridge.connect()
        self.assertTrue(status.connected)
        self.assertTrue(status.ready)
        self.assertEqual(status.bridge_name, "mock")

    def test_auto_fill_open_and_close_position(self) -> None:
        bridge = MockBridge(auto_fill=True)
        bridge.connect()

        res_open = bridge.submit_order(
            OrderIntent(
                contract="CFFEX.IF2612",
                side="BUY",
                offset="OPEN",
                quantity=2,
                price_type="LIMIT",
                price="4010.2",
                client_order_id="cid-1",
            )
        )
        self.assertTrue(res_open.ok)
        self.assertEqual(res_open.status, OrderStatus.FILLED)
        self.assertTrue(is_terminal_order_status(res_open.status))

        positions = bridge.get_positions()
        self.assertEqual(len(positions), 1)
        self.assertEqual(positions[0].contract, "CFFEX.IF2612")
        self.assertEqual(positions[0].direction, "LONG")
        self.assertEqual(positions[0].today_qty, 2)
        self.assertEqual(positions[0].total_qty, 2)

        res_close = bridge.submit_order(
            OrderIntent(
                contract="CFFEX.IF2612",
                side="SELL",
                offset="CLOSE_TODAY",
                quantity=1,
                price_type="OPPONENT",
                client_order_id="cid-2",
            )
        )
        self.assertTrue(res_close.ok)
        self.assertEqual(res_close.status, OrderStatus.FILLED)
        positions_after = bridge.get_positions()
        self.assertEqual(positions_after[0].today_qty, 1)
        self.assertEqual(positions_after[0].total_qty, 1)
        self.assertEqual(len(bridge.get_trades()), 2)

    def test_resting_order_partial_fill_and_cancel(self) -> None:
        bridge = MockBridge(auto_fill=False)
        bridge.connect()

        res = bridge.submit_order(
            OrderIntent(
                contract="SHFE.ru2701",
                side="SELL",
                offset="OPEN",
                quantity=3,
                price_type="LIMIT",
                price="17500",
                client_order_id="cid-3",
            )
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.status, OrderStatus.SUBMITTED)
        assert res.order_id is not None

        partial = bridge.fill_order(res.order_id, fill_qty=1, fill_price=Decimal("17505"))
        self.assertEqual(partial.status, OrderStatus.PARTIAL)
        self.assertEqual(partial.filled_quantity, 1)

        cancel_res = bridge.cancel_order(res.order_id)
        self.assertTrue(cancel_res.ok)
        self.assertEqual(cancel_res.status, OrderStatus.CANCELED)
        self.assertEqual(bridge.get_positions()[0].total_qty, 1)

    def test_dry_run_does_not_mutate_positions(self) -> None:
        bridge = MockBridge(auto_fill=True, dry_run=True)
        bridge.connect()
        res = bridge.submit_order(
            OrderIntent(
                contract="DCE.y2701",
                side="BUY",
                offset="OPEN",
                quantity=1,
                price_type="OPPONENT",
                client_order_id="cid-dry",
            )
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.reason, "DRY_RUN_CANCELLED")
        self.assertEqual(bridge.get_positions(), [])
        self.assertEqual(bridge.get_orders(), [])


if __name__ == "__main__":
    unittest.main()
