"""Regression tests for v0.3.1 M1 §4–§6 (R03, R05, R06, R11, R12, R18, R19)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from bridges.mock import MockBridge
from contracts import AccountSnapshot, BridgeError, BridgeStatus, Order, OrderIntent, OrderStatus, Position, Trade
from strategy_core.execution.types import SendState
from strategy_core.runtime import MultiSymbolRunner, default_trade_settings, run_once
from strategy_core.state import (
    apply_order_fill_to_state,
    default_symbol_state,
    reconcile_symbol_state,
)
from strategy_core.state.reconcile import sync_account_trades

_BJ = timezone(timedelta(hours=8))

_RU_SPEC = {
    "name": "橡胶(上期所)",
    "contract_id": "SHFE.ru2705",
    "wh6_code": "ru2705",
    "tick_size": "5",
    "multiplier": "10",
    "open_offset": "160",
    "stop_offset": "40",
    "profit_offset": "145",
    "half_close_ratio": "0.4",
    "order_volume": 1,
}


def _acct(
    *,
    positions: list[Position] | None = None,
    orders: list[Order] | None = None,
    trades: list[Trade] | None = None,
    positions_complete: bool = True,
    orders_complete: bool = True,
    trades_complete: bool = True,
) -> AccountSnapshot:
    return AccountSnapshot(
        captured_at="2026-12-22T10:00:01+08:00",
        equity=Decimal("900000"),
        available=Decimal("850000"),
        risk_ratio=Decimal("0.05"),
        margin=Decimal("50000"),
        frozen_margin=Decimal("0"),
        positions=positions if positions is not None else [],
        orders=orders if orders is not None else [],
        trades=trades,
        extra={
            "account_id": "SIM-001",
            "positions_complete": positions_complete,
            "orders_complete": orders_complete,
            "trades_complete": trades_complete,
        },
    )


class _NoopFeed:
    def start(self, contracts) -> None:
        return None

    def poll_supervision(self) -> None:
        return None

    def drain_snapshots(self) -> list:
        return []

    def status(self) -> dict:
        return {"state": "CONNECTED"}

    def close(self) -> None:
        return None


class _ScriptedAccountBridge(MockBridge):
    def __init__(self, snapshots: list[AccountSnapshot]) -> None:
        super().__init__(auto_fill=False)
        self._snapshots = list(snapshots)
        self._idx = 0
        self.sent_intents: list[OrderIntent] = []

    def get_account(self) -> AccountSnapshot:
        snap = self._snapshots[min(self._idx, len(self._snapshots) - 1)]
        self._idx += 1
        return snap

    def submit_order(self, intent: OrderIntent, *, before_send_boundary=None, check_execution_allowed=None):
        self.sent_intents.append(intent)
        return super().submit_order(
            intent,
            before_send_boundary=before_send_boundary,
            check_execution_allowed=check_execution_allowed,
        )


class V031M1S4SingleClaimTests(unittest.TestCase):
    """R05, R18, R19."""

    def test_r05_interleaved_partial_trade_then_2411_full_then_second_trade_sums_to_2(self) -> None:
        cid = "SHFE.ru2705"
        st = default_symbol_state()
        st["pending_order"] = {
            "order_id": "O-SPLIT",
            "native_id": "O-SPLIT",
            "client_order_id": "C-SPLIT",
            "effect": "OPEN",
            "direction": "LONG",
            "original_qty": 2,
            "quantity": 2,
            "filled_qty": 0,
            "applied_fill_qty": 0,
            "send_state": SendState.NATIVE_SEEN.value,
            "status": "SUBMITTED",
            "trading_day": "2026-12-22",
            "target": {"direction": "LONG", "quantity": 2, "theory": "20020", "stop": "40", "profit": "145"},
        }
        # 1) 2412 shows first split fill T1=1
        reconcile_symbol_state(
            st,
            cid,
            _acct(
                positions=[Position(cid, "LONG", today_qty=1, yesterday_qty=0, total_qty=1)],
                orders=[Order("O-SPLIT", cid, "BUY", "OPEN", 2, 1, OrderStatus.PARTIAL)],
                trades=[Trade("T1", "O-SPLIT", cid, "BUY", "OPEN", 1, Decimal("20020"))],
            ),
            trading_day="2026-12-22",
        )
        # 2) 2411 shows FILLED 2 before T2 arrives in 2412
        reconcile_symbol_state(
            st,
            cid,
            _acct(
                positions=[Position(cid, "LONG", today_qty=2, yesterday_qty=0, total_qty=2)],
                orders=[Order("O-SPLIT", cid, "BUY", "OPEN", 2, 2, OrderStatus.FILLED)],
                trades=[Trade("T1", "O-SPLIT", cid, "BUY", "OPEN", 1, Decimal("20020"))],
            ),
            trading_day="2026-12-22",
        )
        total_mid = sum(f["quantity"] for f in st["fills"] if f.get("order_id") == "O-SPLIT")
        self.assertEqual(total_mid, 2)

        # 3) T2=1 arrives in 2412, plus duplicate T1/T2 replay -> must stay strictly 2
        sync_account_trades(
            st,
            cid,
            _acct(
                trades=[
                    Trade("T1", "O-SPLIT", cid, "BUY", "OPEN", 1, Decimal("20020")),
                    Trade("T2", "O-SPLIT", cid, "BUY", "OPEN", 1, Decimal("20020")),
                    Trade("T2", "O-SPLIT", cid, "BUY", "OPEN", 1, Decimal("20020")),
                ]
            ),
            trading_day="2026-12-22",
        )
        total_final = sum(f["quantity"] for f in st["fills"] if f.get("order_id") == "O-SPLIT")
        self.assertEqual(total_final, 2)

    def test_r18_expired_open_does_not_claim_new_order_in_same_or_next_round(self) -> None:
        cid = "SHFE.ru2705"
        st = default_symbol_state()
        st["expired_pending_orders"] = [
            {
                "client_order_id": "C-OLD",
                "effect": "OPEN",
                "direction": "LONG",
                "original_qty": 1,
                "quantity": 1,
                "filled_qty": 0,
                "applied_fill_qty": 0,
                "baseline_order_ids": [],
                "local_ttl_expiry": True,
                "expired_at": 925.0,
                "submitted_at": 900.0,
                "send_state": SendState.UNKNOWN.value,
                "trading_day": "2026-12-22",
                "target": {"direction": "LONG", "quantity": 1, "theory": "20020", "stop": "40", "profit": "145"},
            }
        ]
        st["pending_order"] = {
            "order_id": "new",
            "native_id": "new",
            "client_order_id": "C-NEW",
            "effect": "OPEN",
            "direction": "LONG",
            "original_qty": 1,
            "quantity": 1,
            "filled_qty": 0,
            "applied_fill_qty": 0,
            "baseline_order_ids": [],
            "send_state": SendState.NATIVE_SEEN.value,
            "status": "SUBMITTED",
            "trading_day": "2026-12-22",
            "target": {"direction": "LONG", "quantity": 1, "theory": "20020", "stop": "40", "profit": "145"},
        }
        acct = _acct(
            positions=[Position(cid, "LONG", today_qty=1, yesterday_qty=0, total_qty=1)],
            orders=[Order("new", cid, "BUY", "OPEN", 1, 1, OrderStatus.FILLED, client_order_id="C-NEW")],
            trades=None,
            trades_complete=False,
        )
        warns1 = reconcile_symbol_state(st, cid, acct, trading_day="2026-12-22", now_ts=1000.0)
        self.assertIsNone(st["pending_order"])
        self.assertFalse(any(w.startswith("PENDING_LATE_REBOUND:new") for w in warns1))
        self.assertFalse(st.get("day_stop", False))
        self.assertEqual(sum(f["quantity"] for f in st["fills"]), 1)

        # Next round (and after restart): old expired entry STILL must not claim "new".
        warns2 = reconcile_symbol_state(st, cid, acct, trading_day="2026-12-22", now_ts=1005.0)
        self.assertFalse(any(w.startswith("PENDING_LATE_REBOUND:new") for w in warns2))
        self.assertFalse(st.get("day_stop", False))
        self.assertEqual(sum(f["quantity"] for f in st["fills"]), 1)

    def test_r19_bound_order_missing_in_2411_but_covered_by_stable_2412_trades_resolves(self) -> None:
        cid = "SHFE.ru2705"
        st = default_symbol_state()
        st["pending_order"] = {
            "order_id": "O-2412",
            "native_id": "O-2412",
            "client_order_id": "C-2412",
            "effect": "OPEN",
            "direction": "LONG",
            "original_qty": 1,
            "quantity": 1,
            "filled_qty": 0,
            "applied_fill_qty": 0,
            "send_state": SendState.NATIVE_SEEN.value,
            "status": "SUBMITTED",
            "trading_day": "2026-12-22",
            "target": {"direction": "LONG", "quantity": 1, "theory": "20020", "stop": "40", "profit": "145"},
        }
        acct_full = _acct(
            positions=[Position(cid, "LONG", today_qty=1, yesterday_qty=0, total_qty=1)],
            orders=[],  # 2411 omits the row
            trades=[Trade("T-2412-1", "O-2412", cid, "BUY", "OPEN", 1, Decimal("20020"))],
            orders_complete=True,
            trades_complete=True,
        )
        warns = reconcile_symbol_state(st, cid, acct_full, trading_day="2026-12-22", now_ts=1000.0)
        self.assertIsNone(st["pending_order"])
        self.assertIsNotNone(st["position"])
        self.assertEqual(st["position"]["actual_qty"], 1)
        self.assertTrue(any(w.startswith("PENDING_TERMINAL_BY_TRADES:O-2412") for w in warns))

        # Partial fill in 2412 (1/2) keeps pending_order alive and protects filled qty.
        st_part = default_symbol_state()
        st_part["pending_order"] = {
            "order_id": "O-PART",
            "native_id": "O-PART",
            "client_order_id": "C-PART",
            "effect": "OPEN",
            "direction": "LONG",
            "original_qty": 2,
            "quantity": 2,
            "filled_qty": 0,
            "applied_fill_qty": 0,
            "send_state": SendState.NATIVE_SEEN.value,
            "status": "SUBMITTED",
            "trading_day": "2026-12-22",
            "target": {"direction": "LONG", "quantity": 2, "theory": "20020", "stop": "40", "profit": "145"},
        }
        acct_part = _acct(
            positions=[Position(cid, "LONG", today_qty=1, yesterday_qty=0, total_qty=1)],
            orders=[],
            trades=[Trade("T-PART-1", "O-PART", cid, "BUY", "OPEN", 1, Decimal("20020"))],
        )
        reconcile_symbol_state(st_part, cid, acct_part, trading_day="2026-12-22", now_ts=1000.0)
        self.assertIsNotNone(st_part["pending_order"])
        self.assertEqual(st_part["pending_order"]["filled_qty"], 1)
        self.assertIsNotNone(st_part["position"])
        self.assertEqual(st_part["position"]["actual_qty"], 1)


class V031M1S5TicklessAccountSyncTests(unittest.TestCase):
    """R06, R11: tickless periodic sync schedules same-dir quantity changes & disappearance."""

    def test_r06_tickless_sync_shrinks_and_clears_position_on_manual_close(self) -> None:
        cid = "SHFE.ru2705"
        snap1 = _acct(positions=[Position(cid, "LONG", today_qty=1, yesterday_qty=0, total_qty=1)], trades=[])
        snap2 = _acct(positions=[], trades=[])
        with tempfile.TemporaryDirectory() as tmp:
            bridge = _ScriptedAccountBridge([snap1, snap2])
            bridge.connect()
            runner = MultiSymbolRunner(
                symbols=[_RU_SPEC],
                state_path=Path(tmp) / "state.json",
                ctp_front="",
                broker_id="9999",
                settings=default_trade_settings(),
                bridge=bridge,
                market_feed=_NoopFeed(),
            )
            st = runner.state_by_symbol[cid]
            st["trading_day"] = "2026-12-22"
            st["startup_inferred_day"] = "2026-12-22"
            st["startup_inferred_source"] = "trades"
            st["position"] = {
                "direction": "LONG",
                "actual_qty": 2,
                "target_max_qty": 2,
                "exit_target": None,
                "theory": "20020",
                "stop": "40",
                "profit": "145",
                "peak": "0",
                "protected": False,
                "half_stage": 0,
            }
            runner._pending_reconcile_interval = 0.0
            runner.step(now=datetime(2026, 12, 22, 10, 0, 1, tzinfo=_BJ))
            self.assertEqual(st["position"]["actual_qty"], 1)
            self.assertEqual(st["position"]["target_max_qty"], 1)
            self.assertEqual(len(bridge.sent_intents), 0)

            # First empty snapshot without a close order awaits 2-frame confirmation.
            runner.step(now=datetime(2026, 12, 22, 10, 0, 4, tzinfo=_BJ))
            self.assertIsNotNone(st["position"])
            self.assertEqual(st.get("pos_absent_confirm_count"), 1)
            self.assertEqual(len(bridge.sent_intents), 0)

            # Second independent empty snapshot confirms manual close and clears position.
            runner.step(now=datetime(2026, 12, 22, 10, 0, 7, tzinfo=_BJ))
            self.assertIsNone(st["position"])
            self.assertEqual(len(bridge.sent_intents), 0)

    def test_r11_tickless_sync_confirms_and_converges_same_dir_excess_across_snapshots(self) -> None:
        cid = "SHFE.ru2705"
        snap_excess = _acct(positions=[Position(cid, "LONG", today_qty=2, yesterday_qty=0, total_qty=2)], trades=[])
        snap_incomplete = _acct(positions=[], positions_complete=False, orders_complete=False, trades=[])
        with tempfile.TemporaryDirectory() as tmp:
            bridge = _ScriptedAccountBridge([snap_excess, snap_incomplete, snap_excess, snap_excess])
            bridge.connect()
            runner = MultiSymbolRunner(
                symbols=[_RU_SPEC],
                state_path=Path(tmp) / "state.json",
                ctp_front="",
                broker_id="9999",
                settings=default_trade_settings(),
                bridge=bridge,
                market_feed=_NoopFeed(),
            )
            st = runner.state_by_symbol[cid]
            st["trading_day"] = "2026-12-22"
            st["startup_inferred_day"] = "2026-12-22"
            st["startup_inferred_source"] = "trades"
            st["position"] = {
                "direction": "LONG",
                "actual_qty": 1,
                "target_max_qty": 1,
                "exit_target": None,
                "theory": "20020",
                "stop": "40",
                "profit": "145",
                "peak": "0",
                "protected": False,
                "half_stage": 0,
            }
            runner._pending_reconcile_interval = 0.0

            # 1st complete excess snapshot: confirm_count=1, no close sent yet
            runner.step(now=datetime(2026, 12, 22, 10, 0, 1, tzinfo=_BJ))
            self.assertEqual(st["position"]["target_max_qty"], 1)
            self.assertEqual(st["same_dir_excess_confirm_count"], 1)
            self.assertEqual(len(bridge.sent_intents), 0)

            # Incomplete snapshot: interrupts continuity and resets confirm count to 0
            runner.step(now=datetime(2026, 12, 22, 10, 0, 3, tzinfo=_BJ))
            self.assertEqual(st["same_dir_excess_confirm_count"], 0)
            self.assertEqual(len(bridge.sent_intents), 0)

            # 1st complete excess snapshot after interruption: restarts confirm_count at 1 (no close yet)
            runner.step(now=datetime(2026, 12, 22, 10, 0, 5, tzinfo=_BJ))
            self.assertEqual(st["same_dir_excess_confirm_count"], 1)
            self.assertEqual(len(bridge.sent_intents), 0)

            # 2nd consecutive complete excess snapshot: confirm_count=2 -> sends 1 lot close ONLY
            runner.step(now=datetime(2026, 12, 22, 10, 0, 7, tzinfo=_BJ))
            self.assertEqual(len(bridge.sent_intents), 1)
            self.assertEqual(bridge.sent_intents[0].quantity, 1)
            self.assertEqual(bridge.sent_intents[0].side, "SELL")


class V031M1S6StopAndSessionBoundaryTests(unittest.TestCase):
    """R03, R12: stop inside connect() cancels relaunch; session boundary aborts queued click."""

    def test_r12_stop_requested_during_connect_prevents_launch_and_login(self) -> None:
        from workbench.services.engine_controller import EngineWorker

        class _StopDuringConnectBridge(MockBridge):
            def __init__(self) -> None:
                super().__init__(auto_fill=False)
                self.launch_called = False
                self.worker_ref = None

            def get_status(self) -> BridgeStatus:
                return BridgeStatus(
                    connected=False,
                    ready=False,
                    bridge_name="wh6",
                    account_id="SIM",
                    account_connected=False,
                    dry_run=False,
                    message="disconnected",
                )

            def connect(self) -> None:
                if self.worker_ref is not None:
                    self.worker_ref.request_stop()
                raise BridgeError("connect failed", code="E_WH6_DISCONNECTED")

            def launch_and_login(self) -> None:
                self.launch_called = True

        bridge = _StopDuringConnectBridge()
        worker = EngineWorker(
            {"symbols": [_RU_SPEC], "trade": default_trade_settings()},
            bridge=bridge,
            market_feed=_NoopFeed(),
        )
        bridge.worker_ref = worker
        worker._ensure_bridge_prepared()
        self.assertFalse(bridge.launch_called)

    def test_r03_queued_entry_crossing_session_close_aborts_before_submit(self) -> None:
        from strategy_core.market.market_data import normalize_ctp_depth
        import time

        # Intent formed at 14:59:59, clock advances to 15:00:01 before execution check runs.
        cid = "SHFE.ru2705"
        now_box = [datetime(2026, 12, 22, 14, 49, 59, tzinfo=_BJ)]

        def _fake_clock() -> datetime:
            return now_box[0]

        class _ClockAdvancingBridge(MockBridge):
            def __init__(self) -> None:
                super().__init__(auto_fill=False)
                self.sent_intents: list[OrderIntent] = []

            def submit_order(self, intent: OrderIntent, **kwargs):
                cb = kwargs.get("check_execution_allowed")
                if cb is not None:
                    allowed, reason = cb()
                    if not allowed:
                        raise BridgeError(f"blocked:{reason}", code="E_WH6_PRE_SEND", send_possible=False)
                self.sent_intents.append(intent)
                return super().submit_order(intent)

        # Quote at 10:00:01 -> entry is allowed, then advance clock past 15:00:00 before S06 check!
        quote = normalize_ctp_depth(
            {
                "InstrumentID": "ru2705",
                "ExchangeID": "SHFE",
                "ActionDay": "20261222",
                "TradingDay": "20261222",
                "UpdateTime": "10:00:01",
                "UpdateMillisec": 0,
                "LastPrice": 20020.0,
                "BidPrice1": 20015.0,
                "AskPrice1": 20020.0,
                "HighestPrice": 20070.0,
                "LowestPrice": 19860.0,
                "UpperLimitPrice": 21510.0,
                "LowerLimitPrice": 18695.0,
            },
            contract_id=cid,
            source_epoch=1,
            recv_seq=1,
            received_mono_ns=time.monotonic_ns(),
            tick_size="5",
        )
        now_box[0] = datetime(2026, 12, 22, 15, 0, 1, tzinfo=_BJ)
        bridge = _ClockAdvancingBridge()
        bridge.connect()
        st = default_symbol_state()
        out, res = run_once(
            state=st,
            snapshot=quote,
            account=_acct(trades=[]),
            frame={"wall_time": "2026-12-22T10:00:01+08:00"},
            spec=_RU_SPEC,
            settings=default_trade_settings(),
            bridge=bridge,
            contract_id=cid,
            clock=_fake_clock,
        )
        self.assertEqual(len(bridge.sent_intents), 0)
        self.assertIsNone(res)
        self.assertIn("EXECUTION_STOPPED", out["decision"]["reason"])


if __name__ == "__main__":
    unittest.main()
