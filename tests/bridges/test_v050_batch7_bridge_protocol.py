"""Contract tests for v0.5.0 Batch 7 (S03): unified TradingBridge protocol & boundary callback invariants."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import inspect
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from bridges.mock import MockBridge
from bridges.wh6 import WH6Bridge
from contracts import AccountSnapshot, BridgeError, Order, OrderIntent, OrderStatus, TradingBridge
from strategy_core.market.market_data import MarketQuoteSnapshot
from strategy_core.runtime import default_symbol_spec, default_trade_settings, run_once
from strategy_core.state import StateStore, default_symbol_state
from tests.fakedata.fault_mock_bridge import FaultMockBridge

_BJ = timezone(timedelta(hours=8))
_CID = "SHFE.ao2702"
_REPO_ROOT = Path(__file__).resolve().parents[2]


def _ao_spec() -> dict:
    return default_symbol_spec() | {
        "contract_id": _CID,
        "wh6_code": "ao2702",
        "tick_size": "1",
        "multiplier": "20",
        "open_offset": "20",
        "stop_offset": "15",
        "profit_offset": "40",
        "order_volume": 1,
    }


def _ao_quote(dt: datetime) -> MarketQuoteSnapshot:
    return MarketQuoteSnapshot(
        contract_id=_CID,
        source="CTP",
        source_instance="test",
        source_epoch=1,
        recv_seq=1,
        trading_day="2026-12-23",
        session_id="DAY",
        source_time_raw=dt.strftime("%Y%m%d|%Y%m%d|%H:%M:%S.000"),
        source_time_utc=dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        source_precision_ns=1_000_000,
        received_mono_ns=1_000_000_000,
        received_utc_ns=int(dt.timestamp() * 1_000_000_000),
        last="2657",
        day_high="2677",
        day_low="2655",
        bid1="2657",
        ask1="2657",
        tick_size="1",
        lower_limit="2400",
        upper_limit="2900",
        open="2675",
    )


class TestBatch7BridgeProtocol(unittest.TestCase):
    def test_protocol_and_implementations_expose_fixed_write_signatures(self) -> None:
        for cls in (TradingBridge, MockBridge, WH6Bridge, FaultMockBridge):
            with self.subTest(cls=cls.__name__):
                sub_params = set(inspect.signature(cls.submit_order).parameters)
                can_params = set(inspect.signature(cls.cancel_order).parameters)
                self.assertTrue({"before_send_boundary", "check_execution_allowed"}.issubset(sub_params))
                self.assertTrue({"before_cancel_boundary", "check_execution_allowed"}.issubset(can_params))

        # Static guard: zero inspect.signature write probes left in Core or WH6Bridge
        for rel in (
            "src/strategy_core/runtime/order_dispatch.py",
            "src/strategy_core/runtime/runner.py",
            "src/bridges/wh6/bridge.py",
        ):
            src_text = (_REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn("inspect.signature", src_text, f"Residual inspect.signature found in {rel}")

    def test_s03_fault_matrix_mock_bridge_direct_contract(self) -> None:
        intent = OrderIntent(
            contract=_CID,
            side="SELL",
            offset="OPEN",
            quantity=1,
            price_type="LIMIT",
            price=Decimal("2657"),
            client_order_id="cli-s03-1",
        )

        # 1) Denied by check_execution_allowed -> 0 boundary calls, 0 writes
        b_deny = MockBridge(auto_fill=True)
        b_deny.connect()
        boundary_calls = 0

        def _on_boundary(_b: dict) -> None:
            nonlocal boundary_calls
            boundary_calls += 1

        res_deny = b_deny.submit_order(
            intent,
            before_send_boundary=_on_boundary,
            check_execution_allowed=lambda: (False, "USER_STOPPED"),
        )
        self.assertFalse(res_deny.ok)
        self.assertEqual(res_deny.status, OrderStatus.REJECTED)
        self.assertTrue((res_deny.raw_details or {}).get("definitely_not_sent"))
        self.assertEqual(boundary_calls, 0)
        self.assertEqual(b_deny.submitted_intents, [])
        self.assertEqual(b_deny.get_orders(), [])

        # 2) dry_run -> 0 boundary calls, 0 real orders/positions
        b_dry = MockBridge(auto_fill=True, dry_run=True)
        b_dry.connect()
        res_dry = b_dry.submit_order(intent, before_send_boundary=_on_boundary)
        self.assertTrue(res_dry.ok)
        self.assertEqual(res_dry.status, OrderStatus.DRY_RUN)
        self.assertEqual(boundary_calls, 0)
        self.assertEqual(b_dry.get_orders(), [])

        # 3) Boundary persistence throws -> 1 attempt, 0 internal writes
        b_err = MockBridge(auto_fill=True)
        b_err.connect()
        attempts = 0

        def _boom(_b: dict) -> None:
            nonlocal attempts
            attempts += 1
            raise BridgeError("disk full", code="E_STATE_PERSIST_FAILED", send_possible=False)

        with self.assertRaises(BridgeError) as ctx:
            b_err.submit_order(intent, before_send_boundary=_boom)
        self.assertEqual(ctx.exception.code, "E_STATE_PERSIST_FAILED")
        self.assertEqual(attempts, 1)
        self.assertEqual(b_err.submitted_intents, [])
        self.assertEqual(b_err.get_orders(), [])
        self.assertEqual(b_err.get_positions(), [])

        # 4) Normal submit -> boundary runs strictly BEFORE internal order/position mutation, exactly once
        b_ok = MockBridge(auto_fill=True)
        b_ok.connect()
        order_count_at_boundary: list[int] = []
        pos_count_at_boundary: list[int] = []

        def _observe_before(_b: dict) -> None:
            order_count_at_boundary.append(len(b_ok.get_orders()))
            pos_count_at_boundary.append(len(b_ok.get_positions()))

        res_ok = b_ok.submit_order(intent, before_send_boundary=_observe_before)
        self.assertTrue(res_ok.ok)
        self.assertEqual(res_ok.status, OrderStatus.FILLED)
        self.assertEqual(order_count_at_boundary, [0])
        self.assertEqual(pos_count_at_boundary, [0])
        self.assertEqual(len(b_ok.get_orders()), 1)
        self.assertEqual(len(b_ok.get_positions()), 1)

        # 5) Cancel on already FILLED order -> 0 cancel boundary calls, returns FILLED terminal status
        cancel_boundary_calls = 0

        def _on_cancel_boundary() -> None:
            nonlocal cancel_boundary_calls
            cancel_boundary_calls += 1

        res_can_filled = b_ok.cancel_order(res_ok.order_id or "", before_cancel_boundary=_on_cancel_boundary)
        self.assertFalse(res_can_filled.ok)
        self.assertEqual(res_can_filled.status, OrderStatus.FILLED)
        self.assertEqual(cancel_boundary_calls, 0)
        self.assertTrue((res_can_filled.raw_details or {}).get("definitely_not_sent"))

    def test_s03_core_end_to_end_ack_loss_and_persist_failure_invariants(self) -> None:
        t0 = datetime(2026, 12, 23, 10, 5, 0, tzinfo=_BJ)

        # 1) Ack loss after boundary -> 1 boundary persist, 1 write, UNKNOWN preserved without replay
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.json")
            st = default_symbol_state()
            bridge = FaultMockBridge(auto_fill=True, equity=Decimal("1000000"), available=Decimal("850000"))
            bridge.connect()
            bridge.ack_loss_remaining = 1
            _out, res = run_once(
                state=st,
                snapshot=_ao_quote(t0),
                account=bridge.get_account(),
                frame={"wall_time": t0.isoformat()},
                spec=_ao_spec(),
                settings=default_trade_settings(),
                bridge=bridge,
                contract_id=_CID,
                store=store,
                all_states={_CID: st},
                clock=lambda: t0,
            )
            assert res is not None
            self.assertEqual(res.status, OrderStatus.UNKNOWN)
            self.assertEqual(len(bridge.submitted_intents), 1)
            self.assertIsNotNone(st["pending_order"])
            self.assertIsNotNone(store.load()[_CID]["pending_order"])

            # Read-only incomplete table snapshot does NOT clear UNKNOWN or replay
            stale_acct = AccountSnapshot(
                captured_at=(t0 + timedelta(seconds=2)).isoformat(),
                positions=None,
                orders=None,
                trades=None,
                extra={"positions_complete": False, "orders_complete": False, "trades_complete": False},
            )
            _out2, res2 = run_once(
                state=st,
                snapshot=_ao_quote(t0 + timedelta(seconds=2)),
                account=stale_acct,
                frame={"wall_time": (t0 + timedelta(seconds=2)).isoformat()},
                spec=_ao_spec(),
                settings=default_trade_settings(),
                bridge=bridge,
                contract_id=_CID,
                store=store,
                all_states={_CID: st},
                clock=lambda: t0 + timedelta(seconds=2),
            )
            self.assertIsNone(res2)
            self.assertEqual(len(bridge.submitted_intents), 1)
            self.assertIsNotNone(st["pending_order"])

        # 2) Boundary StateStore.save throws -> 0 real writes, no stale pending_order
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.json")
            st = default_symbol_state()
            bridge = MockBridge(auto_fill=True, equity=Decimal("1000000"), available=Decimal("850000"))
            bridge.connect()
            with patch.object(store, "save", side_effect=OSError("disk full")):
                _out, res = run_once(
                    state=st,
                    snapshot=_ao_quote(t0),
                    account=bridge.get_account(),
                    frame={"wall_time": t0.isoformat()},
                    spec=_ao_spec(),
                    settings=default_trade_settings(),
                    bridge=bridge,
                    contract_id=_CID,
                    store=store,
                    all_states={_CID: st},
                    clock=lambda: t0,
                )
            assert res is not None
            self.assertEqual(res.status, OrderStatus.REJECTED)
            self.assertEqual((res.raw_details or {}).get("error_code"), "E_STATE_PERSIST_FAILED")
            self.assertEqual(bridge.submitted_intents, [])
            self.assertEqual(bridge.get_orders(), [])
            self.assertIsNone(st["pending_order"])


if __name__ == "__main__":
    unittest.main()
