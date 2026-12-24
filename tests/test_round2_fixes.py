"""Targeted regression & acceptance tests for Round-2 fixes (FIX-01 .. FIX-07)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bridges.mock import MockBridge
from bridges.wh6.bridge import WH6Bridge, map_wh6_order_status, normalize_wh6_orders
from bridges.wh6.executor import ExecutionResult as WH6ExecResult, WH6Executor
from bridges.wh6.guard import WH6ProcessInfo, WH6SafetyError, verify_simulation_process
from bridges.wh6.launcher import WH6Credentials, launch_and_login_wh6
from bridges.wh6.reader import AccountSnapshot as WH6RawSnapshot
from bridges.wh6.recovery import RecoveryConfig
from bridges.wh6.ui_tree import DialogObservation
from contracts import (
    AccountSnapshot,
    BridgeError,
    ExecutionResult,
    Order,
    OrderIntent,
    OrderStatus,
    Position,
)
from strategy_core.market.market_data import normalize_ctp_depth
from strategy_core.runtime import MultiSymbolRunner, run_once
from strategy_core.runtime.runner import _record_order_outcome
from strategy_core.scheduling import SessionWindow, TradingCalendar, resolve_session_window
from strategy_core.state import StateStore, default_symbol_state, reconcile_symbol_state

_BJ = timezone(timedelta(hours=8))


def _fake_proc(pid: int = 1001, masked_account: str = "1234****78") -> WH6ProcessInfo:
    return WH6ProcessInfo(
        pid=pid,
        exe_path=r"D:\wh6模拟版\mytrader_wh.exe",
        main_hwnd=1000 + pid,
        wh6_version="6.8.964",
        masked_account=masked_account,
        caption=f"文华财经wh6(模拟版) {masked_account}",
    )


def _raw_snap(orders: list[dict[str, str]], pid: int = 1001) -> WH6RawSnapshot:
    return WH6RawSnapshot(
        captured_at="2026-12-18T10:00:00+08:00",
        process=_fake_proc(pid),
        account_hwnd=2000,
        account_window_minimized=False,
        current_contract="rb2701",
        funds={},
        positions=[],
        orders=orders,
        trades=[],
    )


class Fix04UnifiedOrderStatusParsingTests(unittest.TestCase):
    """FIX-04: Unified WH6 order status & filled-quantity parsing across Executor and Bridge."""

    def test_status_table_exact_mappings_and_synthetic_guards(self) -> None:
        cases = [
            ("未成交", OrderStatus.SUBMITTED),
            ("已报", OrderStatus.SUBMITTED),
            ("已发", OrderStatus.SUBMITTED),
            ("全挂", OrderStatus.SUBMITTED),
            ("排队中", OrderStatus.SUBMITTED),
            ("已排队", OrderStatus.SUBMITTED),
            ("待报", OrderStatus.SUBMITTED),
            ("部成", OrderStatus.PARTIAL),
            ("部挂", OrderStatus.PARTIAL),
            ("部分成交", OrderStatus.PARTIAL),
            ("全成", OrderStatus.FILLED),
            ("全部成交", OrderStatus.FILLED),
            ("全撤", OrderStatus.CANCELED),
            ("已撤", OrderStatus.CANCELED),
            ("已撤单", OrderStatus.CANCELED),
            ("部成已撤", OrderStatus.CANCELED),
            ("部成部撤", OrderStatus.CANCELED),
            ("废单", OrderStatus.REJECTED),
            ("已拒绝", OrderStatus.REJECTED),
            ("", OrderStatus.UNKNOWN),
            (None, OrderStatus.UNKNOWN),
            ("未知状态", OrderStatus.UNKNOWN),
            ("撤单中", OrderStatus.UNKNOWN),
            ("尚未成交", OrderStatus.UNKNOWN),
            ("ORDER:未成交:10088", OrderStatus.SUBMITTED),
            ("ORDER:全成:10088", OrderStatus.FILLED),
            ("ORDER:撤单中:10088", OrderStatus.UNKNOWN),
            ("UNKNOWN_TIMEOUT", OrderStatus.UNKNOWN),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(map_wh6_order_status(raw), expected)

    def test_filled_qty_parsing_distinguishes_zero_missing_and_invalid(self) -> None:
        self.assertEqual(WH6Executor._parse_row_filled_qty({"已成交": "0"}), 0)
        self.assertEqual(WH6Executor._parse_row_filled_qty({"已成交": "1"}), 1)
        self.assertEqual(WH6Executor._parse_row_filled_qty({"成交手数": "3"}), 3)
        self.assertEqual(WH6Executor._parse_row_filled_qty({"已成": "2"}), 2)
        self.assertIsNone(WH6Executor._parse_row_filled_qty({"状态": "未成交"}))
        self.assertIsNone(WH6Executor._parse_row_filled_qty({"已成交": ""}))
        self.assertIsNone(WH6Executor._parse_row_filled_qty({"已成交": "1/3"}))
        self.assertIsNone(WH6Executor._parse_row_filled_qty({"已成交": "N/A"}))

        orders = normalize_wh6_orders(
            [
                {
                    "合同号": "O-1",
                    "合约": "rb2701",
                    "买卖": "买",
                    "开平": "开",
                    "委托数量": "3",
                    "已成交": "1/3",
                    "状态": "部成",
                },
                {
                    "合同号": "O-2",
                    "合约": "rb2701",
                    "买卖": "买",
                    "开平": "开",
                    "委托数量": "3",
                    "成交手数": "2",
                    "状态": "部成已撤",
                },
            ]
        )
        assert orders is not None
        self.assertEqual(orders[0].filled_quantity, 0)
        self.assertEqual(orders[0].status, OrderStatus.PARTIAL)
        self.assertEqual(orders[1].filled_quantity, 2)
        self.assertEqual(orders[1].status, OrderStatus.CANCELED)

    def test_executor_reconcile_cancel_does_not_misclassify_unfilled_or_canceling(self) -> None:
        executor = WH6Executor(pid=1001)

        # Non-terminal / unknown statuses must keep polling until timeout -> CANCEL_REQUESTED
        for status_text, expected_qty in [
            ("未成交", 0),
            ("已报", 0),
            ("排队中", 0),
            ("部成", 1),
            ("部分成交", 1),
            ("撤单中", 0),
            ("未知状态", None),
            ("", None),
        ]:
            with self.subTest(status=status_text):
                row = {"合同号": "C-1", "状态": status_text}
                if expected_qty is not None:
                    row["已成交"] = str(expected_qty)
                snap = _raw_snap([row])
                with (
                    patch("bridges.wh6.executor.collect_dialogs", return_value=[]),
                    patch("bridges.wh6.executor.read_account_snapshot", return_value=snap),
                    patch("bridges.wh6.executor.time.sleep"),
                    patch("bridges.wh6.executor.time.monotonic", side_effect=[0.0, 0.2, 2.0]),
                ):
                    res = executor._reconcile_cancel_status(1001, 2000, "C-1", texts=[], dry_run=False, timeout=1.0)
                self.assertFalse(res.ok)
                self.assertEqual(res.reason, "CANCEL_REQUESTED")
                self.assertEqual(res.filled_quantity, expected_qty)

        # Terminal statuses must terminate immediately with accurate semantics
        for status_text, qty_str, exp_ok, exp_reason_prefix, exp_qty in [
            ("全成", "3", False, "FILLED:", 3),
            ("全部成交", "", False, "FILLED:", None),
            ("全撤", "0", True, "CANCELED", 0),
            ("已撤", "0", True, "CANCELED", 0),
            ("已撤单", "0", True, "CANCELED", 0),
            ("部成已撤", "1", True, "CANCELED", 1),
            ("部成部撤", "2", True, "CANCELED", 2),
            ("废单", "0", False, "CANCEL_REJECTED:", 0),
            ("已拒绝", "0", False, "CANCEL_REJECTED:", 0),
        ]:
            with self.subTest(terminal_status=status_text):
                row = {"合同号": "C-2", "状态": status_text}
                if qty_str:
                    row["已成交"] = qty_str
                snap = _raw_snap([row])
                with (
                    patch("bridges.wh6.executor.collect_dialogs", return_value=[]),
                    patch("bridges.wh6.executor.read_account_snapshot", return_value=snap),
                    patch("bridges.wh6.executor.time.sleep"),
                ):
                    res = executor._reconcile_cancel_status(1001, 2000, "C-2", texts=[], dry_run=False, timeout=1.0)
                self.assertEqual(res.ok, exp_ok)
                self.assertTrue(res.reason.startswith(exp_reason_prefix), res.reason)
                self.assertEqual(res.filled_quantity, exp_qty)

    def test_executor_cancel_no_dialog_branch_uses_unified_status(self) -> None:
        executor = WH6Executor(pid=1001)
        for status_text in ("未成交", "撤单中"):
            with self.subTest(no_dialog_status=status_text):
                snap = _raw_snap([{"合同号": "C-9", "状态": status_text, "已成交": "0"}])
                with (
                    patch.object(executor, "_prepare", return_value=(1001, 2000, snap)),
                    patch("bridges.wh6.executor._select_list_row", return_value=True),
                    patch("bridges.wh6.executor._read_selected_list_row", return_value={"合同号": "C-9"}),
                    patch("bridges.wh6.executor._find_child_by_aid", return_value=5555),
                    patch("bridges.wh6.executor._click_hwnd"),
                    patch("bridges.wh6.executor.collect_dialogs", return_value=[]),
                    patch("bridges.wh6.executor.read_account_snapshot", return_value=snap),
                    patch("bridges.wh6.executor.time.sleep"),
                    patch("bridges.wh6.executor.time.monotonic", side_effect=[0.0, 3.0]),
                ):
                    res = executor._cancel_order_locked("C-9", dry_run=False)
                self.assertFalse(res.ok)
                self.assertEqual(res.reason, "UNKNOWN")
                self.assertFalse(res.definitely_not_sent)

    def test_bridge_cancel_status_does_not_assume_submitted_when_unreadable(self) -> None:
        status, cancel_state = WH6Bridge._map_cancel_status(
            WH6ExecResult(
                ok=False,
                dry_run=False,
                reason="CANCEL_REQUESTED",
                dialog_texts=[],
                reconciled_status=None,
                filled_quantity=None,
            )
        )
        self.assertEqual(status, OrderStatus.UNKNOWN)
        self.assertEqual(cancel_state, "CANCEL_REQUESTED")

    def test_executor_reconcile_after_submit_waits_past_transient_empty_contract_no(self) -> None:
        executor = WH6Executor(pid=1001)
        # Poll 1: transient WH6 row with '已发' and empty 合同号; Poll 2: settled '全挂' with assigned 合同号
        snap1 = _raw_snap([{"合约": "y2701", "状态": "已发", "合同号": ""}])
        snap2 = _raw_snap([{"合约": "y2701", "状态": "全挂", "合同号": "2L3D434052"}])
        with (
            patch("bridges.wh6.executor.collect_dialogs", return_value=[]),
            patch("bridges.wh6.executor.read_account_snapshot", side_effect=[snap1, snap2]),
            patch("bridges.wh6.executor.time.sleep"),
        ):
            reconciled = executor.reconcile_after_submit(1001, 2000, "y2701", [], timeout=3.0)
        self.assertEqual(reconciled, "ORDER:全挂:2L3D434052")
        self.assertEqual(map_wh6_order_status(reconciled), OrderStatus.SUBMITTED)

        # Immediate broker rejection with empty 合同号 still returns REJECTED promptly
        snap_rej = _raw_snap([{"合约": "y2701", "状态": "废单", "合同号": "", "状态说明": "资金不足"}])
        with (
            patch("bridges.wh6.executor.collect_dialogs", return_value=[]),
            patch("bridges.wh6.executor.read_account_snapshot", return_value=snap_rej),
            patch("bridges.wh6.executor.time.sleep"),
        ):
            reconciled_rej = executor.reconcile_after_submit(1001, 2000, "y2701", [], timeout=3.0)
        self.assertEqual(reconciled_rej, "REJECTED:废单:资金不足")


def _make_quote(
    contract_id: str,
    last: float,
    *,
    time_str: str = "10:00:00",
    day: str = "20261218",
    trading_day: str | None = None,
):
    exch, sym = contract_id.split(".", 1)
    return normalize_ctp_depth(
        {
            "InstrumentID": sym,
            "ExchangeID": exch,
            "ActionDay": day,
            "TradingDay": trading_day or day,
            "UpdateTime": time_str,
            "UpdateMillisec": 0,
            "LastPrice": last,
            "BidPrice1": last - 1.0,
            "AskPrice1": last + 1.0,
            "HighestPrice": last + 20.0,
            "LowestPrice": last - 20.0,
            "UpperLimitPrice": last + 500.0,
            "LowerLimitPrice": last - 500.0,
        },
        contract_id=contract_id,
        source_epoch=1,
        recv_seq=1,
        received_mono_ns=time.monotonic_ns(),
        tick_size="1",
    )


class _ScriptedCancelBridge(MockBridge):
    """MockBridge subclass allowing scripted cancel_order ExecutionResult responses."""

    def __init__(self, cancel_responses: list[ExecutionResult], *, auto_fill: bool = True) -> None:
        super().__init__(auto_fill=auto_fill)
        self._cancel_responses = list(cancel_responses)
        self.cancel_calls: list[str] = []

    def cancel_order(
        self,
        order_id: str,
        *,
        before_cancel_boundary=None,
        check_execution_allowed=None,
    ) -> ExecutionResult:
        if check_execution_allowed is not None:
            allowed, deny_reason = check_execution_allowed()
            if not allowed:
                return ExecutionResult(
                    ok=False,
                    status=OrderStatus.REJECTED,
                    reason=f"INTENT_EXPIRED:{deny_reason}",
                    order_id=order_id,
                    raw_details={"definitely_not_sent": True, "send_possible": False},
                )
        if before_cancel_boundary is not None and not self.dry_run:
            before_cancel_boundary()
        self.cancel_calls.append(order_id)
        if self._cancel_responses:
            return self._cancel_responses.pop(0)
        return super().cancel_order(order_id)


class Fix01CancelFillAndProtectionTests(unittest.TestCase):
    """FIX-01: Cancel-fill quantity field, delayed position refresh, idempotency & exit protection."""

    def _spec(self, volume: int = 3) -> dict:
        return {
            "contract_id": "SHFE.rb2701",
            "tick_size": "1",
            "multiplier": "10",
            "open_offset": "20",
            "stop_offset": "10",
            "profit_offset": "30",
            "order_volume": volume,
        }

    def _session(self) -> SessionWindow:
        return SessionWindow(
            trading_day="2026-12-18",
            session_open="2026-12-18T09:00:00+08:00",
            session_close="2026-12-18T15:00:00+08:00",
            is_opening_session=True,
            force_close_at_end=True,
        )

    def _acct(self, *, positions=None, orders=None) -> AccountSnapshot:
        return AccountSnapshot(
            captured_at="2026-12-18T10:00:00+08:00",
            equity=Decimal("1000000"),
            available=Decimal("850000"),
            risk_ratio=Decimal("0.15"),
            positions=positions,
            orders=orders,
            trades=[],
        )

    def _seed_production_pending_open(
        self,
        state: dict,
        *,
        qty: int = 3,
        order_id: str = "ORD-101",
        theory: str = "3500",
        stop: str = "10",
        profit: str = "30",
        entry_kind: str = "NORMAL_ENTRY",
    ) -> None:
        intent = OrderIntent(
            contract="SHFE.rb2701",
            side="BUY",
            offset="OPEN",
            quantity=qty,
            price_type="LIMIT",
            price=theory,
            client_order_id=f"cli-{order_id}",
        )
        res = ExecutionResult(
            ok=True,
            status=OrderStatus.SUBMITTED,
            reason="SUBMITTED",
            order_id=order_id,
            client_order_id=intent.client_order_id,
            contract=intent.contract,
        )
        target_meta = {
            "direction": "LONG",
            "quantity": qty,
            "theory": theory,
            "stop": stop,
            "profit": profit,
        }
        _record_order_outcome(
            state,
            intent,
            res,
            trading_day="2026-12-18",
            target_meta=target_meta,
            entry_kind=entry_kind,
            is_night=False,
        )
        # Ensure production field 'original_qty' is set and NO hand-written 'quantity' alias exists
        self.assertEqual(state["pending_order"]["original_qty"], qty)
        self.assertNotIn("quantity", state["pending_order"])
        state["pending_order"]["submitted_at"] = time.time() - 120.0

    def test_t01_01_production_pending_filled_with_missing_qty_uses_original_qty(self) -> None:
        st = default_symbol_state()
        self._seed_production_pending_open(st, qty=3, order_id="ORD-T0101")
        bridge = _ScriptedCancelBridge(
            [
                ExecutionResult(
                    ok=False,
                    status=OrderStatus.FILLED,
                    reason="FILLED:全部成交",
                    order_id="ORD-T0101",
                    contract="SHFE.rb2701",
                    raw_details={"filled_quantity": None, "reconciled_status": "全部成交"},
                )
            ]
        )
        bridge.connect()
        acct = self._acct(
            positions=[],
            orders=[
                Order(
                    order_id="ORD-T0101",
                    contract="SHFE.rb2701",
                    side="BUY",
                    offset="OPEN",
                    quantity=3,
                    filled_quantity=0,
                    status=OrderStatus.SUBMITTED,
                )
            ],
        )
        out, res = run_once(
            state=st,
            snapshot=_make_quote("SHFE.rb2701", 3500.0),
            account=acct,
            frame={"wall_time": "2026-12-18T10:02:00+08:00"},
            spec=self._spec(3),
            settings={"pending_cancel_seconds": 60, "block_trading_breaks": False},
            bridge=bridge,
            session_window=self._session(),
            contract_id="SHFE.rb2701",
        )
        self.assertEqual(out["decision"]["reason"], "PENDING_TIMEOUT_CANCEL")
        self.assertIsNotNone(res)
        self.assertIsNone(st["pending_order"])
        self.assertEqual(len(st["fills"]), 1)
        self.assertEqual(st["fills"][0]["quantity"], 3)
        self.assertIsNotNone(st["position"])
        self.assertEqual(st["position"]["direction"], "LONG")
        self.assertEqual(st["position"]["actual_qty"], 3)
        self.assertEqual(st["position"]["theory"], "3500")
        self.assertEqual(st["position"]["stop"], "10")
        self.assertEqual(st["position"]["profit"], "30")
        self.assertIsNotNone(st.get("last_open_target"))

    def test_t01_02_open_partial_fill_then_cancel_protects_only_filled_qty(self) -> None:
        st = default_symbol_state()
        self._seed_production_pending_open(st, qty=2, order_id="ORD-T0102")
        bridge = _ScriptedCancelBridge(
            [
                ExecutionResult(
                    ok=True,
                    status=OrderStatus.CANCELED,
                    reason="CANCELED",
                    order_id="ORD-T0102",
                    contract="SHFE.rb2701",
                    raw_details={"filled_quantity": 1, "reconciled_status": "部成已撤"},
                )
            ]
        )
        bridge.connect()
        acct = self._acct(positions=[], orders=[])
        run_once(
            state=st,
            snapshot=_make_quote("SHFE.rb2701", 3500.0),
            account=acct,
            frame={"wall_time": "2026-12-18T10:02:00+08:00"},
            spec=self._spec(2),
            settings={"pending_cancel_seconds": 60, "block_trading_breaks": False},
            bridge=bridge,
            session_window=self._session(),
            contract_id="SHFE.rb2701",
        )
        self.assertIsNone(st["pending_order"])
        self.assertEqual(len(st["fills"]), 1)
        self.assertEqual(st["fills"][0]["quantity"], 1)
        self.assertIsNotNone(st["position"])
        self.assertEqual(st["position"]["actual_qty"], 1)
        self.assertEqual(st["position"]["stop"], "10")

    def test_t01_03_delayed_position_refresh_preserves_target_and_blocks_duplicate_open(self) -> None:
        st = default_symbol_state()
        self._seed_production_pending_open(
            st, qty=3, order_id="ORD-T0103", theory="3500", stop="10", profit="30", entry_kind="CONTINUATION_ENTRY"
        )
        bridge = _ScriptedCancelBridge(
            [
                ExecutionResult(
                    ok=False,
                    status=OrderStatus.FILLED,
                    reason="FILLED:全成",
                    order_id="ORD-T0103",
                    contract="SHFE.rb2701",
                    raw_details={"filled_quantity": 3, "reconciled_status": "全成"},
                )
            ],
            auto_fill=True,
        )
        bridge.connect()
        # Cycle T: account.positions is still empty (1 cycle behind)
        acct_stale = self._acct(positions=[], orders=[])
        run_once(
            state=st,
            snapshot=_make_quote("SHFE.rb2701", 3500.0, time_str="10:02:00"),
            account=acct_stale,
            frame={"wall_time": "2026-12-18T10:02:00+08:00"},
            spec=self._spec(3),
            settings={"pending_cancel_seconds": 60, "block_trading_breaks": False},
            bridge=bridge,
            session_window=self._session(),
            contract_id="SHFE.rb2701",
        )
        self.assertIsNone(st["pending_order"])
        self.assertEqual(len(bridge.submitted_intents), 0)

        # Simulate persistence across restart + delayed position arriving on Cycle T+1
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.json")
            store.save({"SHFE.rb2701": st})
            reloaded = store.load()["SHFE.rb2701"]

        acct_fresh = self._acct(
            positions=[Position(contract="SHFE.rb2701", direction="LONG", today_qty=3, yesterday_qty=0, total_qty=3)],
            orders=[],
        )
        # Price still satisfies entry trigger (day_low=3480, open_offset=20 -> 3500) -> must NOT duplicate open
        out_next, res_next = run_once(
            state=reloaded,
            snapshot=_make_quote("SHFE.rb2701", 3501.0, time_str="10:02:05"),
            account=acct_fresh,
            frame={"wall_time": "2026-12-18T10:02:05+08:00"},
            spec=self._spec(3),
            settings={"pending_cancel_seconds": 60, "block_trading_breaks": False, "geometry_filter_enabled": False},
            bridge=bridge,
            session_window=self._session(),
            contract_id="SHFE.rb2701",
        )
        self.assertEqual(out_next["decision"]["reason"], "HOLD_PROTECT")
        self.assertIsNone(res_next)
        self.assertEqual(len(bridge.submitted_intents), 0)
        self.assertEqual(reloaded["position"]["actual_qty"], 3)
        self.assertEqual(reloaded["position"]["theory"], "3500")
        self.assertEqual(reloaded["position"]["stop"], "10")
        self.assertEqual(reloaded["position"]["profit"], "30")
        self.assertEqual(reloaded["position"]["entry_kind"], "CONTINUATION_ENTRY")

    def test_t01_04_duplicate_terminal_and_already_synced_position_do_not_double_count(self) -> None:
        # Case A: account.positions ALREADY shows 3 lots on the same cycle cancel returns FILLED -> owned stays 3
        st = default_symbol_state()
        self._seed_production_pending_open(st, qty=3, order_id="ORD-T0104A")
        bridge = _ScriptedCancelBridge(
            [
                ExecutionResult(
                    ok=False,
                    status=OrderStatus.FILLED,
                    reason="FILLED:全成",
                    order_id="ORD-T0104A",
                    contract="SHFE.rb2701",
                    raw_details={"filled_quantity": 3, "reconciled_status": "全成"},
                )
            ]
        )
        bridge.connect()
        acct_already_pos = self._acct(
            positions=[Position(contract="SHFE.rb2701", direction="LONG", today_qty=3, yesterday_qty=0, total_qty=3)],
            orders=[],
        )
        run_once(
            state=st,
            snapshot=_make_quote("SHFE.rb2701", 3500.0),
            account=acct_already_pos,
            frame={"wall_time": "2026-12-18T10:02:00+08:00"},
            spec=self._spec(3),
            settings={"pending_cancel_seconds": 60, "block_trading_breaks": False},
            bridge=bridge,
            session_window=self._session(),
            contract_id="SHFE.rb2701",
        )
        self.assertEqual(st["position"]["actual_qty"], 3)
        self.assertEqual(sum(f["quantity"] for f in st["fills"]), 3)

        # Case B: duplicate terminal reconciliation after restart -> idempotent
        terminal_order = Order(
            order_id="ORD-T0104A",
            contract="SHFE.rb2701",
            side="BUY",
            offset="OPEN",
            quantity=3,
            filled_quantity=3,
            status=OrderStatus.FILLED,
        )
        st["pending_order"] = {
            "order_id": "ORD-T0104A",
            "native_id": "ORD-T0104A",
            "client_order_id": "cli-ORD-T0104A",
            "effect": "OPEN",
            "direction": "LONG",
            "original_qty": 3,
            "filled_qty": 0,
            "target": {"direction": "LONG", "theory": "3500", "stop": "10", "profit": "30"},
        }
        reconcile_symbol_state(
            st,
            "SHFE.rb2701",
            self._acct(
                positions=[
                    Position(contract="SHFE.rb2701", direction="LONG", today_qty=3, yesterday_qty=0, total_qty=3)
                ],
                orders=[terminal_order],
            ),
            trading_day="2026-12-18",
        )
        self.assertEqual(st["position"]["actual_qty"], 3)
        self.assertEqual(len(st["fills"]), 1)
        self.assertEqual(st["fills"][0]["quantity"], 3)

    def test_t01_05_unconfirmed_unknown_or_unreadable_orders_preserve_pending(self) -> None:
        for status, reason in (
            (OrderStatus.SUBMITTED, "CANCEL_REQUESTED"),
            (OrderStatus.UNKNOWN, "CANCEL_REQUESTED"),
            (OrderStatus.PARTIAL, "CANCEL_REQUESTED"),
            (OrderStatus.REJECTED, "CANCEL_REJECTED:BUSY"),
        ):
            with self.subTest(status=status, reason=reason):
                st = default_symbol_state()
                self._seed_production_pending_open(st, qty=3, order_id="ORD-T0105")
                bridge = _ScriptedCancelBridge(
                    [
                        ExecutionResult(
                            ok=False,
                            status=status,
                            reason=reason,
                            order_id="ORD-T0105",
                            contract="SHFE.rb2701",
                            raw_details={"filled_quantity": None},
                        )
                    ]
                )
                bridge.connect()
                acct = self._acct(positions=[], orders=None)
                run_once(
                    state=st,
                    snapshot=_make_quote("SHFE.rb2701", 3500.0),
                    account=acct,
                    frame={"wall_time": "2026-12-18T10:02:00+08:00"},
                    spec=self._spec(3),
                    settings={"pending_cancel_seconds": 60, "block_trading_breaks": False},
                    bridge=bridge,
                    session_window=self._session(),
                    contract_id="SHFE.rb2701",
                )
                self.assertIsNotNone(st["pending_order"])
                self.assertEqual(st["fills"], [])
                self.assertIsNone(st["position"])

    def test_t01_06_close_partial_fill_then_cancel_keeps_remaining_position_and_exit_target(self) -> None:
        st = default_symbol_state()
        st["position"] = {
            "direction": "LONG",
            "owned": 2,
            "theory": "3500",
            "stop": "10",
            "profit": "30",
            "peak": "0",
            "protected": False,
            "half_stage": 0,
            "exit_target": 0,
            "entry_kind": "NORMAL_ENTRY",
        }
        close_intent = OrderIntent(
            contract="SHFE.rb2701",
            side="SELL",
            offset="CLOSE_TODAY",
            quantity=2,
            price_type="LIMIT",
            price="3490",
            client_order_id="cli-close-1",
        )
        _record_order_outcome(
            st,
            close_intent,
            ExecutionResult(
                ok=True,
                status=OrderStatus.SUBMITTED,
                reason="SUBMITTED",
                order_id="ORD-CLOSE-1",
                client_order_id="cli-close-1",
                contract="SHFE.rb2701",
            ),
            trading_day="2026-12-18",
        )
        st["pending_order"]["submitted_at"] = time.time() - 120.0

        bridge = _ScriptedCancelBridge(
            [
                ExecutionResult(
                    ok=True,
                    status=OrderStatus.CANCELED,
                    reason="CANCELED",
                    order_id="ORD-CLOSE-1",
                    contract="SHFE.rb2701",
                    raw_details={"filled_quantity": 1, "reconciled_status": "部成已撤"},
                )
            ],
            auto_fill=True,
        )
        bridge.connect()
        bridge.seed_position("SHFE.rb2701", "LONG", today_qty=2)

        # Cycle T: account snapshot still has 2 lots when cancel confirms 1 lot filled + 1 canceled
        acct_stale = self._acct(
            positions=[Position(contract="SHFE.rb2701", direction="LONG", today_qty=2, yesterday_qty=0, total_qty=2)],
            orders=[],
        )
        run_once(
            state=st,
            snapshot=_make_quote("SHFE.rb2701", 3488.0),
            account=acct_stale,
            frame={"wall_time": "2026-12-18T10:02:00+08:00"},
            spec=self._spec(2),
            settings={"pending_cancel_seconds": 60, "block_trading_breaks": False, "exit_retry_cooldown_seconds": 0},
            bridge=bridge,
            session_window=self._session(),
            contract_id="SHFE.rb2701",
        )
        self.assertIsNone(st["pending_order"])
        self.assertIsNotNone(st["position"])
        # New contract: actual_qty reflects latest 2410 observation (still 2 on stale snapshot),
        # while close_plan & target_max_qty record the 1-lot cancel fill so remaining E == 1.
        self.assertEqual(st["position"]["actual_qty"], 2)
        self.assertEqual(st["position"]["target_max_qty"], 1)
        from strategy_core.state import plan_effective_remaining

        self.assertEqual(plan_effective_remaining(st.get("close_plan")), 1)
        self.assertEqual(st["position"]["exit_target"], 0)
        self.assertTrue(any(f["effect"] == "REDUCE" and f["quantity"] == 1 for f in st["fills"]))

        # Cycle T+1: broker position updated to 1 lot -> EXIT_RETRY dispatches close for remaining 1 lot
        acct_next = self._acct(
            positions=[Position(contract="SHFE.rb2701", direction="LONG", today_qty=1, yesterday_qty=0, total_qty=1)],
            orders=[],
        )
        out2, res2 = run_once(
            state=st,
            snapshot=_make_quote("SHFE.rb2701", 3488.0, time_str="10:02:10"),
            account=acct_next,
            frame={"wall_time": "2026-12-18T10:02:10+08:00"},
            spec=self._spec(2),
            settings={"pending_cancel_seconds": 60, "block_trading_breaks": False, "exit_retry_cooldown_seconds": 0},
            bridge=bridge,
            session_window=self._session(),
            contract_id="SHFE.rb2701",
        )
        self.assertEqual(out2["decision"]["reason"], "EXIT_RETRY")
        self.assertIsNotNone(res2)
        self.assertEqual(len(bridge.submitted_intents), 1)
        self.assertEqual(bridge.submitted_intents[0].side, "SELL")
        self.assertEqual(bridge.submitted_intents[0].quantity, 1)

    def test_t01_07_filled_during_cancel_then_triggers_stop_loss_and_take_profit_exits(self) -> None:
        for exit_price, expected_reason in ((3489.0, "STOP_LOSS"), (3531.0, "TAKE_PROFIT")):
            with self.subTest(expected_reason=expected_reason):
                st = default_symbol_state()
                self._seed_production_pending_open(
                    st, qty=3, order_id=f"ORD-{expected_reason}", theory="3500", stop="10", profit="30"
                )
                bridge = _ScriptedCancelBridge(
                    [
                        ExecutionResult(
                            ok=False,
                            status=OrderStatus.FILLED,
                            reason="FILLED:全部成交",
                            order_id=f"ORD-{expected_reason}",
                            contract="SHFE.rb2701",
                            raw_details={"filled_quantity": None},
                        )
                    ],
                    auto_fill=True,
                )
                bridge.connect()
                # Cycle T: filled during cancel while positions still empty
                run_once(
                    state=st,
                    snapshot=_make_quote("SHFE.rb2701", 3500.0, time_str="10:02:00"),
                    account=self._acct(positions=[], orders=[]),
                    frame={"wall_time": "2026-12-18T10:02:00+08:00"},
                    spec=self._spec(3),
                    settings={"pending_cancel_seconds": 60, "block_trading_breaks": False},
                    bridge=bridge,
                    session_window=self._session(),
                    contract_id="SHFE.rb2701",
                )
                # Cycle T+1: position arrives AND price hits stop-loss / take-profit
                bridge.seed_position("SHFE.rb2701", "LONG", today_qty=3)
                out_exit, res_exit = run_once(
                    state=st,
                    snapshot=_make_quote("SHFE.rb2701", exit_price, time_str="10:02:10"),
                    account=bridge.get_account(),
                    frame={"wall_time": "2026-12-18T10:02:10+08:00"},
                    spec=self._spec(3),
                    settings={"pending_cancel_seconds": 60, "block_trading_breaks": False},
                    bridge=bridge,
                    session_window=self._session(),
                    contract_id="SHFE.rb2701",
                )
                self.assertEqual(out_exit["decision"]["reason"], expected_reason)
                self.assertIsNotNone(res_exit)
                self.assertEqual(len(bridge.submitted_intents), 1)
                self.assertEqual(bridge.submitted_intents[0].side, "SELL")
                self.assertEqual(bridge.submitted_intents[0].offset, "CLOSE_TODAY")
                self.assertEqual(bridge.submitted_intents[0].quantity, 3)


class Fix02StalePidAndRecoveryTests(unittest.TestCase):
    """FIX-02: Real Launcher PID rediscovery, identity/account guard, disconnect rebind & post-recovery sync."""

    def test_t02_01_dead_pid_rediscovers_new_pid_through_real_launcher_and_rebinds_all(self) -> None:
        bridge = WH6Bridge(
            pid=1001,
            dry_run=True,
            recovery_config=RecoveryConfig(enabled=True, non_trading_silent=False, retry_cooldown_seconds=0.0),
            auto_start_watchdog=False,
        )
        bridge._bind_process(_fake_proc(1001))
        old_executor = bridge._executor

        state = {"pids": [], "launched": False, "verify_calls": []}

        class _DummyPopen:
            pid = 2002

        def _fake_popen(*_args, **_kwargs):
            state["launched"] = True
            state["pids"] = [2002]
            return _DummyPopen()

        def _fake_verify(pid=None, *, expected_account=None):
            state["verify_calls"].append((pid, expected_account))
            if pid == 1001:
                raise WH6SafetyError("process 1001 exited")
            if state["launched"] and pid in (None, 2002):
                return _fake_proc(2002, masked_account="1234****78")
            raise WH6SafetyError("not ready")

        with tempfile.TemporaryDirectory() as tmp:
            fake_exe = Path(tmp) / "mytrader_wh.exe"
            fake_exe.write_bytes(b"MZ")
            cred_file = Path(tmp) / "creds.json"
            cred_file.write_text('{"wh6_account": "12345678", "wh6_password": "secret"}', encoding="utf-8")
            bridge._recovery.exe_path = str(fake_exe)
            bridge._recovery.credentials_file = str(cred_file)
            bridge._recovery._verify = lambda _pid: (_ for _ in ()).throw(WH6SafetyError("1001 exited"))
            bridge._recovery._launch = lambda **kw: launch_and_login_wh6(**kw, timeout=0.15)
            bridge._recovery._verify_account = lambda _pid: True

            with (
                patch("bridges.wh6.launcher.verify_simulation_process", side_effect=_fake_verify),
                patch("bridges.wh6.launcher._find_wh6_pids", side_effect=lambda: list(state["pids"])),
                patch("bridges.wh6.launcher.subprocess.Popen", side_effect=_fake_popen) as popen_mock,
                patch("bridges.wh6.launcher._enum_visible_windows", return_value=[]),
                patch("bridges.wh6.launcher.time.sleep"),
            ):
                outcome = bridge._recovery.recover_step()

        self.assertEqual(outcome, "RECOVERED")
        self.assertEqual(popen_mock.call_count, 1)
        self.assertEqual(bridge.pid, 2002)
        self.assertEqual(bridge._recovery.pid, 2002)
        assert bridge._process is not None and bridge._executor is not None
        self.assertEqual(bridge._process.pid, 2002)
        self.assertEqual(bridge._executor.pid, 2002)
        self.assertIsNot(bridge._executor, old_executor)

    def test_t02_02_alive_logged_out_pid_reuses_process_without_spawning_duplicate(self) -> None:
        verify_attempts = {"n": 0}

        def _fake_verify(pid=None, *, expected_account=None):
            verify_attempts["n"] += 1
            if pid != 1001:
                raise AssertionError(f"Expected existing alive pid 1001, got {pid}")
            if verify_attempts["n"] >= 3:
                return _fake_proc(1001, masked_account="1234****78")
            raise WH6SafetyError("not logged in yet")

        with tempfile.TemporaryDirectory() as tmp:
            fake_exe = Path(tmp) / "mytrader_wh.exe"
            fake_exe.write_bytes(b"MZ")
            cred_file = Path(tmp) / "creds.json"
            cred_file.write_text('{"wh6_account": "12345678", "wh6_password": "secret"}', encoding="utf-8")

            with (
                patch("bridges.wh6.launcher.verify_simulation_process", side_effect=_fake_verify),
                patch("bridges.wh6.launcher._find_wh6_pids", return_value=[1001]),
                patch("bridges.wh6.launcher.subprocess.Popen") as popen_mock,
                patch("bridges.wh6.launcher._enum_visible_windows", return_value=[]),
                patch("bridges.wh6.launcher.time.sleep"),
            ):
                proc = launch_and_login_wh6(
                    exe_path=fake_exe,
                    credentials_file=cred_file,
                    pid=1001,
                    timeout=5.0,
                )

        self.assertEqual(proc.pid, 1001)
        self.assertEqual(popen_mock.call_count, 0)

    def test_t02_03_disconnect_recovery_rebinds_new_pid_across_bridge_and_executor(self) -> None:
        bridge = WH6Bridge(
            pid=1001,
            dry_run=True,
            recovery_config=RecoveryConfig(enabled=True, non_trading_silent=False, retry_cooldown_seconds=0.0),
            auto_start_watchdog=False,
        )
        bridge._bind_process(_fake_proc(1001))
        old_executor = bridge._executor

        disconnect_dlg = DialogObservation(
            hwnd=777,
            title="警告",
            class_name="#32770",
            body_texts=("交易服务器连接断开，请重新登录",),
            buttons={"确定": 1},
        )
        bridge._recovery._verify = lambda _pid: _fake_proc(1001)
        bridge._recovery._collect_dialogs = lambda _pid: [disconnect_dlg]
        bridge._recovery._dismiss = lambda _dlg, _btn: True
        bridge._recovery._launch = lambda **_kw: _fake_proc(2002)
        bridge._recovery._verify_account = lambda _pid: True

        outcome = bridge._recovery.recover_step()
        self.assertEqual(outcome, "RECOVERED")
        self.assertEqual(bridge.pid, 2002)
        self.assertEqual(bridge._recovery.pid, 2002)
        assert bridge._process is not None and bridge._executor is not None
        self.assertEqual(bridge._process.pid, 2002)
        self.assertEqual(bridge._executor.pid, 2002)
        self.assertIsNot(bridge._executor, old_executor)

    def test_t02_04_ambiguous_candidates_or_account_mismatch_pauses_and_blocks_orders(self) -> None:
        # Case A: multiple mytrader_wh.exe candidates after old PID died -> E_WH6_AMBIGUOUS_PROCESS & pause
        bridge = WH6Bridge(
            pid=1001,
            dry_run=True,
            recovery_config=RecoveryConfig(enabled=True, non_trading_silent=False, retry_cooldown_seconds=0.0),
            auto_start_watchdog=False,
        )
        bridge._bind_process(_fake_proc(1001))

        with tempfile.TemporaryDirectory() as tmp:
            fake_exe = Path(tmp) / "mytrader_wh.exe"
            fake_exe.write_bytes(b"MZ")
            cred_file = Path(tmp) / "creds.json"
            cred_file.write_text('{"wh6_account": "12345678", "wh6_password": "secret"}', encoding="utf-8")
            bridge._recovery.exe_path = str(fake_exe)
            bridge._recovery.credentials_file = str(cred_file)
            bridge._recovery._verify = lambda _pid: (_ for _ in ()).throw(WH6SafetyError("1001 gone"))
            bridge._recovery._launch = lambda **kw: launch_and_login_wh6(**kw, timeout=0.15)

            with (
                patch("bridges.wh6.launcher.verify_simulation_process", side_effect=WH6SafetyError("no")),
                patch("bridges.wh6.launcher._find_wh6_pids", return_value=[2002, 2003]),
                patch("bridges.wh6.launcher.subprocess.Popen") as popen_mock,
            ):
                outcome = bridge._recovery.recover_step()

        self.assertEqual(outcome, "PAUSED")
        self.assertTrue(bridge._recovery.state.paused)
        self.assertTrue(bridge._recovery.state.requires_manual)
        self.assertEqual(popen_mock.call_count, 0)
        with self.assertRaises(BridgeError) as ctx:
            bridge.submit_order(OrderIntent(contract="SHFE.rb2701", side="BUY", offset="OPEN", quantity=1))
        self.assertEqual(ctx.exception.code, "E_WH6_PAUSED")

        # Case B: account mismatch rejected by guard
        with (
            patch("bridges.wh6.guard.psutil.Process") as proc_cls,
            patch("bridges.wh6.guard.win32gui.EnumWindows") as enum_mock,
            patch("bridges.wh6.guard.win32process.GetWindowThreadProcessId", return_value=(1, 2002)),
            patch("bridges.wh6.guard.win32gui.IsWindowVisible", return_value=True),
            patch(
                "bridges.wh6.guard.read_window_text",
                return_value="文华财经wh6 ver6.8.964 模拟 9999****00",
            ),
        ):
            proc_cls.return_value.exe.return_value = r"D:\wh6模拟版\mytrader_wh.exe"
            enum_mock.side_effect = lambda cb, _: cb(12345, None)
            with self.assertRaises(WH6SafetyError):
                verify_simulation_process(2002, expected_account="12345678")

    def test_t02_05_post_recovery_requires_readable_account_and_reconcile_before_entry(self) -> None:
        # Part 1: Bridge recovery keeps paused if account/positions/orders cannot be verified after relaunch
        bridge = WH6Bridge(
            pid=1001,
            dry_run=True,
            recovery_config=RecoveryConfig(enabled=True, non_trading_silent=False, retry_cooldown_seconds=0.0),
            auto_start_watchdog=False,
        )
        bridge._bind_process(_fake_proc(1001))
        bridge._recovery._verify = lambda _pid: (_ for _ in ()).throw(WH6SafetyError("exited"))
        bridge._recovery._launch = lambda **_kw: _fake_proc(2002)
        bridge._recovery._verify_account = lambda _pid: False

        outcome = bridge._recovery.recover_step()
        self.assertEqual(outcome, "RECOVERED_SNAPSHOT_PENDING")
        self.assertFalse(bridge._recovery.state.paused)
        self.assertTrue(bridge._recovery.state.snapshot_pending)
        self.assertTrue(bridge._recovery.state.auto_recovering)

        # Part 2: Strategy Core refuses new entry when account.positions is None (unreconciled snapshot)
        mock_bridge = MockBridge(auto_fill=True)
        mock_bridge.connect()
        st = default_symbol_state()
        spec = {
            "contract_id": "SHFE.rb2701",
            "tick_size": "1",
            "multiplier": "10",
            "open_offset": "10",
            "stop_offset": "5",
            "profit_offset": "20",
            "order_volume": 1,
        }
        session = SessionWindow(
            trading_day="2026-12-18",
            session_open="2026-12-18T09:00:00+08:00",
            session_close="2026-12-18T15:00:00+08:00",
            is_opening_session=True,
            force_close_at_end=True,
        )
        unreadable_acct = AccountSnapshot(
            captured_at="2026-12-18T10:00:00+08:00",
            equity=Decimal("1000000"),
            available=Decimal("850000"),
            risk_ratio=Decimal("0.15"),
            positions=None,
            orders=None,
            trades=None,
        )
        out, res = run_once(
            state=st,
            snapshot=_make_quote("SHFE.rb2701", 3520.0),
            account=unreadable_acct,
            frame={"wall_time": "2026-12-18T10:00:00+08:00"},
            spec=spec,
            settings={"block_trading_breaks": False, "geometry_filter_enabled": False},
            bridge=mock_bridge,
            session_window=session,
            contract_id="SHFE.rb2701",
        )
        self.assertEqual(out["decision"]["reason"], "ACCOUNT_NOT_READY")
        self.assertIsNone(res)
        self.assertEqual(len(mock_bridge.submitted_intents), 0)


class Fix03WatchdogAndIsolationTests(unittest.TestCase):
    """FIX-03: Avoid false Watchdog pauses during normal ops, distinguish lock-busy vs timeout, bound post-isolation calls."""

    def test_t03_01_normal_order_with_confirm_dialog_below_timeout_is_skipped_not_paused(self) -> None:
        bridge = WH6Bridge(
            pid=3001,
            dry_run=False,
            recovery_config=RecoveryConfig(
                enabled=True,
                operation_timeout_seconds=15.0,
                non_trading_silent=False,
            ),
            auto_start_watchdog=False,
        )
        bridge._bind_process(_fake_proc(3001))
        bridge._watchdog._lock_acquire_timeout = 0.05
        bridge._watchdog._verify = lambda _pid: _fake_proc(3001)

        confirm_dlg = DialogObservation(
            hwnd=901,
            title="操作确认",
            class_name="#32770",
            body_texts=("买入开仓 rb2701 1手",),
            buttons={"确定": 1, "取消": 2},
        )
        dismissed: list[int] = []
        bridge._watchdog._collect_dialogs = lambda _pid: [confirm_dlg]
        bridge._recovery._collect_dialogs = lambda _pid: [confirm_dlg]
        bridge._recovery._dismiss = lambda dlg, _btn: dismissed.append(dlg.hwnd) is None or True

        entered = threading.Event()
        release = threading.Event()

        def _normal_submit() -> None:
            with bridge._ui_lock:
                bridge._watchdog.mark_operation_start("submit_order:SHFE.rb2701")
                entered.set()
                release.wait(timeout=2.0)
                bridge._watchdog.mark_operation_end()

        t = threading.Thread(target=_normal_submit, daemon=True)
        t.start()
        self.assertTrue(entered.wait(timeout=1.0))
        try:
            time.sleep(0.10)  # Exceeds 0.05s lock timeout, well under 15s operation timeout
            res = bridge._watchdog.probe_once()
            self.assertEqual(res, "OP_IN_PROGRESS_SKIPPED")
            self.assertFalse(bridge._recovery.state.paused)
            self.assertTrue(bridge._recovery.state.healthy)
            self.assertEqual(dismissed, [])
            self.assertTrue(bridge.get_status().ready)
        finally:
            release.set()
            t.join(timeout=2.0)

    def test_t03_02_brief_lock_contention_defers_probe_without_pausing(self) -> None:
        bridge = WH6Bridge(
            pid=3002,
            dry_run=True,
            recovery_config=RecoveryConfig(
                enabled=True,
                operation_timeout_seconds=15.0,
                non_trading_silent=False,
            ),
            auto_start_watchdog=False,
        )
        bridge._bind_process(_fake_proc(3002))
        bridge._watchdog._lock_acquire_timeout = 0.04
        bridge._watchdog._verify = lambda _pid: _fake_proc(3002)
        safe_dlg = DialogObservation(
            hwnd=902,
            title="温馨提示",
            class_name="#32770",
            body_texts=("公告",),
            buttons={"关闭": 1},
        )
        bridge._watchdog._collect_dialogs = lambda _pid: [safe_dlg]

        entered = threading.Event()
        release = threading.Event()

        def _brief_refresh() -> None:
            with bridge._ui_lock:
                entered.set()
                release.wait(timeout=2.0)

        t = threading.Thread(target=_brief_refresh, daemon=True)
        t.start()
        self.assertTrue(entered.wait(timeout=1.0))
        try:
            res = bridge._watchdog.probe_once()
            self.assertEqual(res, "LOCK_BUSY_DEFERRED")
            self.assertFalse(bridge._recovery.state.paused)
            self.assertTrue(bridge._recovery.state.healthy)
        finally:
            release.set()
            t.join(timeout=2.0)

    def test_t03_03_and_04_real_timeout_isolates_and_subsequent_calls_return_bounded(self) -> None:
        bridge = WH6Bridge(
            pid=3003,
            dry_run=False,
            recovery_config=RecoveryConfig(
                enabled=True,
                operation_timeout_seconds=0.05,
                non_trading_silent=False,
            ),
            auto_start_watchdog=False,
        )
        bridge._bind_process(_fake_proc(3003))
        bridge._lock_wait_timeout = 0.08
        bridge._watchdog._lock_acquire_timeout = 0.05

        entered = threading.Event()
        release = threading.Event()

        def _hung_submit() -> None:
            with bridge._ui_lock:
                bridge._watchdog.mark_operation_start("submit_order:SHFE.rb2701")
                entered.set()
                release.wait(timeout=3.0)
                bridge._watchdog.mark_operation_end()

        t = threading.Thread(target=_hung_submit, daemon=True)
        t.start()
        self.assertTrue(entered.wait(timeout=1.0))
        try:
            time.sleep(0.08)
            t0 = time.monotonic()
            res = bridge._watchdog.probe_once()
            self.assertLess(time.monotonic() - t0, 0.5)
            self.assertEqual(res, "OPERATION_TIMEOUT_RECONCILING")
            self.assertTrue(bridge._recovery.state.reconcile_required)
            self.assertTrue(bridge._recovery.state.in_flight_uncertain)
            self.assertFalse(bridge.get_status().ready)

            # T03-04: submit_order, cancel_order, get_account MUST NOT deadlock while hung thread holds lock
            t_sub = time.monotonic()
            with self.assertRaises(BridgeError) as ctx_sub:
                bridge.submit_order(OrderIntent(contract="SHFE.rb2701", side="BUY", offset="OPEN", quantity=1))
            self.assertLess(time.monotonic() - t_sub, 0.5)
            self.assertIn(ctx_sub.exception.code, {"E_WH6_LOCK_TIMEOUT", "E_WH6_PAUSED"})

            t_can = time.monotonic()
            with self.assertRaises(BridgeError) as ctx_can:
                bridge.cancel_order("ORD-1")
            self.assertLess(time.monotonic() - t_can, 0.5)
            self.assertIn(ctx_can.exception.code, {"E_WH6_LOCK_TIMEOUT", "E_WH6_PAUSED"})

            t_acc = time.monotonic()
            with self.assertRaises(BridgeError) as ctx_acc:
                bridge.get_account()
            self.assertLess(time.monotonic() - t_acc, 0.5)
            self.assertIn(ctx_acc.exception.code, {"E_WH6_LOCK_TIMEOUT", "E_WH6_PAUSED"})
        finally:
            release.set()
            t.join(timeout=2.0)

    def test_t03_05_timed_out_submit_returning_late_requires_reconcile_before_resume(self) -> None:
        bridge = WH6Bridge(
            pid=3005,
            dry_run=False,
            recovery_config=RecoveryConfig(
                enabled=True,
                operation_timeout_seconds=0.05,
                non_trading_silent=False,
            ),
            auto_start_watchdog=False,
        )
        bridge._bind_process(_fake_proc(3005))

        started = threading.Event()
        unblock = threading.Event()
        submit_result: dict = {}

        class _SlowExecutor:
            pid = 3005

            def submit_order(
                self,
                _intent,
                *,
                before_send_boundary=None,
                check_execution_allowed=None,
                client_order_id: str = "",
            ) -> WH6ExecResult:
                del check_execution_allowed, client_order_id
                if before_send_boundary is not None:
                    before_send_boundary({"known_ids": [], "unassigned_counts": {}})
                started.set()
                unblock.wait(timeout=3.0)
                return WH6ExecResult(
                    ok=True,
                    dry_run=False,
                    reason="CONFIRMED",
                    dialog_texts=[],
                    reconciled_status="ORDER:已报:ORD-LATE-1",
                )

        bridge._executor = _SlowExecutor()  # type: ignore[assignment]

        def _call_submit() -> None:
            submit_result["res"] = bridge.submit_order(
                OrderIntent(contract="SHFE.rb2701", side="BUY", offset="OPEN", quantity=1)
            )

        t = threading.Thread(target=_call_submit, daemon=True)
        t.start()
        self.assertTrue(started.wait(timeout=1.0))
        time.sleep(0.08)
        self.assertEqual(bridge._watchdog.probe_once(), "OPERATION_TIMEOUT_RECONCILING")

        # Hung order now finishes and returns late
        unblock.set()
        t.join(timeout=2.0)
        res = submit_result["res"]
        self.assertTrue(res.raw_details.get("timed_out_during_execution"))
        self.assertFalse(bridge._recovery.state.paused)
        self.assertTrue(bridge.get_watchdog_status().get("reconcile_required"))

        # Cannot blindly reset pause before reading/reconciling actual account state
        with self.assertRaises(BridgeError) as ctx_reset:
            bridge.reset_recovery_pause()
        self.assertEqual(ctx_reset.exception.code, "E_RECONCILE_REQUIRED")

        # Merely reading account snapshot must NOT clear reconcile_required / in_flight_uncertain (V01-FIX-03)
        with patch.object(
            bridge,
            "_read_raw_account",
            return_value=_raw_snap(
                [{"合同号": "ORD-LATE-1", "合约": "rb2701", "买卖": "买", "开平": "开", "委托量": "1", "状态": "已报"}],
                pid=3005,
            ),
        ):
            snap = bridge.get_account()
            self.assertEqual(len(snap.orders or []), 1)
            self.assertTrue(bridge.get_watchdog_status().get("reconcile_required"))
            with self.assertRaises(BridgeError) as ctx_still:
                bridge.reset_recovery_pause()
            self.assertEqual(ctx_still.exception.code, "E_RECONCILE_REQUIRED")

            # Only explicit confirm_reconciled() clears isolation before resetting pause
            bridge.confirm_reconciled(snapshot=snap, note="unit-test")
        self.assertFalse(bridge.get_watchdog_status().get("reconcile_required"))
        bridge.reset_recovery_pause()
        self.assertFalse(bridge._recovery.state.paused)
        self.assertTrue(bridge.get_status().ready)

    def test_t03_06_idle_safe_popup_dismissed_and_internal_typeerror_not_retried(self) -> None:
        bridge = WH6Bridge(
            pid=3006,
            dry_run=True,
            recovery_config=RecoveryConfig(enabled=True, non_trading_silent=False),
            auto_start_watchdog=False,
        )
        bridge._bind_process(_fake_proc(3006))

        safe_dlg = DialogObservation(
            hwnd=906,
            title="版本更新提示",
            class_name="#32770",
            body_texts=("发现最新版本",),
            buttons={"关闭": 1},
        )
        dialogs = [safe_dlg]
        dismissed: list[int] = []
        bridge._watchdog._verify = lambda _pid: _fake_proc(3006)
        bridge._watchdog._collect_dialogs = lambda _pid: list(dialogs)
        bridge._recovery._verify = lambda _pid: _fake_proc(3006)
        bridge._recovery._collect_dialogs = lambda _pid: list(dialogs)
        dismiss_fn = lambda dlg, _btn: (dismissed.append(dlg.hwnd), dialogs.clear()) is not None
        bridge._recovery._dismiss = dismiss_fn
        bridge._recovery.popup_guard._dismiss_fn = dismiss_fn

        self.assertEqual(bridge._watchdog.probe_once(), "HEALTHY")
        self.assertEqual(dismissed, [906])

        # Internal TypeError inside recover_step MUST NOT execute recover_step a second time
        calls = 0

        def _buggy_recover() -> str:
            nonlocal calls
            calls += 1
            raise TypeError("internal bug inside recover_step")

        bridge._recovery.recover_step = _buggy_recover  # type: ignore[method-assign]
        bridge._watchdog._collect_dialogs = lambda _pid: [safe_dlg]
        with self.assertRaises(TypeError):
            bridge._watchdog.probe_once()
        self.assertEqual(calls, 1)


class Fix05TradingDayAndCalendarTests(unittest.TestCase):
    """FIX-05: Prevent trading-day rollback, premature break reset, and silent calendar fallback."""

    def _spec(self) -> dict:
        return {
            "contract_id": "SHFE.au2702",
            "tick_size": "0.02",
            "multiplier": "1000",
            "open_offset": "10",
            "stop_offset": "5",
            "profit_offset": "20",
            "order_volume": 1,
        }

    def test_t05_01_friday_night_saturday_morning_monday_day_never_rolls_back(self) -> None:
        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        st = default_symbol_state()
        spec = self._spec()

        # 1) Friday night 2026-12-18 21:05 -> trading_day 2026-12-21
        fri_dt = datetime(2026, 12, 18, 21, 5, tzinfo=_BJ)
        run_once(
            state=st,
            snapshot=_make_quote("SHFE.au2702", 600.0, time_str="21:05:00", day="20261218", trading_day="20261221"),
            account=bridge.get_account(),
            frame={"wall_time": fri_dt.isoformat()},
            spec=spec,
            settings={"block_trading_breaks": True, "geometry_filter_enabled": True},
            bridge=bridge,
            contract_id="SHFE.au2702",
        )
        self.assertEqual(st["trading_day"], "2026-12-21")
        st["day_stop"] = True
        st["day_stop_reason"] = "测试保留风控状态"
        st["stop_streak"] = 2
        st["net_loss"] = "10"

        # 2) Saturday early morning 2026-12-19 01:05 -> still 2026-12-21
        sat_early = datetime(2026, 12, 19, 1, 5, tzinfo=_BJ)
        run_once(
            state=st,
            snapshot=_make_quote("SHFE.au2702", 602.0, time_str="01:05:00", day="20261219", trading_day="20261221"),
            account=bridge.get_account(),
            frame={"wall_time": sat_early.isoformat()},
            spec=spec,
            settings={"block_trading_breaks": True},
            bridge=bridge,
            contract_id="SHFE.au2702",
        )
        self.assertEqual(st["trading_day"], "2026-12-21")
        self.assertIsNotNone(st["night_reference"])
        self.assertFalse(st["night_reference"]["complete"])

        # 3) Saturday morning 2026-12-19 09:00 (forced clock task while pending order filled on broker)
        st["pending_order"] = {
            "order_id": "ORD-SAT-1",
            "native_id": "ORD-SAT-1",
            "client_order_id": "cli-sat-1",
            "effect": "OPEN",
            "direction": "LONG",
            "original_qty": 1,
            "filled_qty": 0,
            "target": {"direction": "LONG", "theory": "602", "stop": "5", "profit": "20"},
        }
        sat_morning = datetime(2026, 12, 19, 9, 0, tzinfo=_BJ)
        acct_with_fill = AccountSnapshot(
            captured_at=sat_morning.isoformat(),
            equity=Decimal("1000000"),
            available=Decimal("850000"),
            risk_ratio=Decimal("0.15"),
            positions=[Position(contract="SHFE.au2702", direction="LONG", today_qty=1, yesterday_qty=0, total_qty=1)],
            orders=[
                Order(
                    order_id="ORD-SAT-1",
                    contract="SHFE.au2702",
                    side="BUY",
                    offset="OPEN",
                    quantity=1,
                    filled_quantity=1,
                    status=OrderStatus.FILLED,
                )
            ],
            trades=[],
        )
        out_sat, res_sat = run_once(
            state=st,
            snapshot=None,
            account=acct_with_fill,
            frame={"wall_time": sat_morning.isoformat()},
            spec=spec,
            settings={"block_trading_breaks": True},
            bridge=bridge,
            contract_id="SHFE.au2702",
        )
        self.assertEqual(out_sat["decision"]["reason"], "TRADING_BREAK")
        self.assertIsNone(res_sat)
        # Trading day and risk/night_reference MUST NOT roll back or reset!
        self.assertEqual(st["trading_day"], "2026-12-21")
        self.assertTrue(st["day_stop"])
        self.assertEqual(st["stop_streak"], 2)
        self.assertEqual(st["net_loss"], "10")
        self.assertIsNotNone(st["night_reference"])
        self.assertFalse(st["night_reference"]["complete"])
        # Reconciliation STILL ran during break and reconciled the filled order & position!
        self.assertIsNone(st["pending_order"])
        self.assertIsNotNone(st["position"])
        self.assertEqual(st["position"]["actual_qty"], 1)

        # 4) Monday morning 2026-12-21 09:05 -> still 2026-12-21, night_reference preserved and now complete
        st["position"] = None
        mon_day = datetime(2026, 12, 21, 9, 5, tzinfo=_BJ)
        run_once(
            state=st,
            snapshot=_make_quote("SHFE.au2702", 603.0, time_str="09:05:00", day="20261221"),
            account=bridge.get_account(),
            frame={"wall_time": mon_day.isoformat()},
            spec=spec,
            settings={"block_trading_breaks": True},
            bridge=bridge,
            contract_id="SHFE.au2702",
        )
        self.assertEqual(st["trading_day"], "2026-12-21")
        self.assertTrue(st["day_stop"])
        self.assertIsNotNone(st["night_reference"])
        self.assertTrue(st["night_reference"]["complete"])

    def test_t05_02_normal_consecutive_trading_day_resets_once(self) -> None:
        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        st = default_symbol_state()
        spec = self._spec()

        d1 = datetime(2026, 12, 16, 10, 0, tzinfo=_BJ)
        run_once(
            state=st,
            snapshot=_make_quote("SHFE.au2702", 600.0, time_str="10:00:00", day="20261216"),
            account=bridge.get_account(),
            frame={"wall_time": d1.isoformat()},
            spec=spec,
            settings={"block_trading_breaks": True},
            bridge=bridge,
            contract_id="SHFE.au2702",
        )
        st["day_stop"] = True
        st["stop_streak"] = 2
        st["target_count"] = 3

        # Next trading day 2026-12-17 resets daily state
        d2 = datetime(2026, 12, 17, 9, 5, tzinfo=_BJ)
        run_once(
            state=st,
            snapshot=_make_quote("SHFE.au2702", 600.0, time_str="09:05:00", day="20261217"),
            account=bridge.get_account(),
            frame={"wall_time": d2.isoformat()},
            spec=spec,
            settings={"block_trading_breaks": True},
            bridge=bridge,
            contract_id="SHFE.au2702",
        )
        self.assertEqual(st["trading_day"], "2026-12-17")
        self.assertFalse(st["day_stop"])
        self.assertEqual(st["stop_streak"], 0)
        self.assertEqual(st["target_count"], 0)

        # Second call on the same day does NOT reset again
        st["target_count"] = 1
        d2_b = datetime(2026, 12, 17, 9, 10, tzinfo=_BJ)
        run_once(
            state=st,
            snapshot=_make_quote("SHFE.au2702", 600.0, time_str="09:10:00", day="20261217"),
            account=bridge.get_account(),
            frame={"wall_time": d2_b.isoformat()},
            spec=spec,
            settings={"block_trading_breaks": True},
            bridge=bridge,
            contract_id="SHFE.au2702",
        )
        self.assertEqual(st["target_count"], 1)

    def test_t05_03_authoritative_calendar_closed_break_does_not_roll_day_prematurely(self) -> None:
        cal = TradingCalendar.from_record(
            {
                "schema_version": "TRADING_CALENDAR/1",
                "calendar_id": "cal-break-test",
                "calendar_version": "v1",
                "complete": True,
                "coverage_from_utc": "2026-12-18T00:00:00Z",
                "coverage_to_utc": "2026-12-22T00:00:00Z",
                "contracts": [
                    {
                        "contract_id": "SHFE.au2702",
                        "sessions": [
                            {
                                "session_id": "fri-day",
                                "trading_day": "2026-12-18",
                                "open_utc": "2026-12-18T01:00:00Z",
                                "close_utc": "2026-12-18T07:00:00Z",
                                "is_opening_session": True,
                                "force_close_at_end": True,
                            },
                            {
                                "session_id": "fri-night",
                                "trading_day": "2026-12-21",
                                "open_utc": "2026-12-18T13:00:00Z",
                                "close_utc": "2026-12-18T18:30:00Z",
                                "is_opening_session": True,
                                "force_close_at_end": False,
                            },
                        ],
                    }
                ],
            }
        )
        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        st = default_symbol_state()
        st["trading_day"] = "2026-12-18"
        st["day_stop"] = True
        st["net_loss"] = "15"

        # Friday 16:00 BJ (08:00 UTC) is closed break before Friday night (2026-12-21)
        fri_break = datetime(2026, 12, 18, 16, 0, tzinfo=_BJ)
        out, res = run_once(
            state=st,
            snapshot=None,
            account=bridge.get_account(),
            frame={"wall_time": fri_break.isoformat()},
            spec=self._spec(),
            settings={"block_trading_breaks": True},
            bridge=bridge,
            calendar=cal,
            contract_id="SHFE.au2702",
        )
        self.assertEqual(out["decision"]["reason"], "TRADING_BREAK")
        self.assertIsNone(res)
        self.assertEqual(st["trading_day"], "2026-12-18")
        self.assertTrue(st["day_stop"])
        self.assertEqual(st["net_loss"], "15")

    def test_t05_04_unknown_coverage_and_broken_calendar_file_diagnose_and_block_entry(self) -> None:
        # Part A: Out-of-coverage calendar MUST NOT fall back to heuristic open trading
        cal = TradingCalendar.from_record(
            {
                "schema_version": "TRADING_CALENDAR/1",
                "calendar_id": "short-cal",
                "calendar_version": "v1",
                "complete": True,
                "coverage_from_utc": "2026-12-15T00:00:00Z",
                "coverage_to_utc": "2026-12-16T00:00:00Z",
                "contracts": [],
            }
        )
        out_of_cov = datetime(2026, 12, 18, 10, 0, tzinfo=_BJ)
        sw = resolve_session_window("SHFE.au2702", out_of_cov, calendar=cal)
        self.assertTrue(sw.from_calendar)
        self.assertTrue(sw.is_break)
        self.assertFalse(sw.trading_day_confirmed)
        self.assertIn(
            sw.calendar_status, {"CONTRACT_COVERAGE_UNKNOWN", "CALENDAR_COVERAGE_UNKNOWN", "CALENDAR_INCOMPLETE"}
        )

        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        st = default_symbol_state()
        st["trading_day"] = "2026-12-17"
        st["day_stop"] = True
        out, res = run_once(
            state=st,
            snapshot=_make_quote("SHFE.au2702", 620.0, time_str="10:00:00", day="20261218"),
            account=bridge.get_account(),
            frame={"wall_time": out_of_cov.isoformat()},
            spec=self._spec(),
            settings={"block_trading_breaks": False, "geometry_filter_enabled": False},
            bridge=bridge,
            calendar=cal,
            contract_id="SHFE.au2702",
        )
        self.assertEqual(out["decision"]["reason"], "CALENDAR_COVERAGE_UNKNOWN")
        self.assertIsNone(res)
        self.assertEqual(st["trading_day"], "2026-12-17")
        self.assertTrue(st["day_stop"])
        self.assertEqual(len(bridge.submitted_intents), 0)

        # Part B: Workbench configured with missing/malformed calendar_file exposes visible diagnostic and fail-closed calendar
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6.QtWidgets import QApplication
            from workbench import StrategyWorkbench
        except ImportError:
            return
        from contracts import load_app_config

        _app = QApplication.instance() or QApplication([])
        cfg_src = Path(__file__).resolve().parents[1] / "config" / "runtime.json"
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_app_config(cfg_src).config
            cfg["calendar_file"] = "nonexistent_calendar.json"
            tmp_cfg = Path(tmp) / "symbols_sim.json"
            tmp_cfg.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
            win = StrategyWorkbench(config_path=tmp_cfg, bridge=MockBridge(), auto_refresh_ms=0)
            try:
                self.assertIn("加载失败", win._calendar_diagnostic)
                self.assertIsNotNone(win._calendar)
                assert win._calendar is not None
                self.assertFalse(win._calendar.is_complete)
            finally:
                win.close()

    def test_t05_05_complete_holiday_calendar_matches_onlinetrader(self) -> None:
        # Pre-holiday last day 2026-09-30 -> National Day holiday -> post-holiday first day 2026-10-08
        record = {
            "schema_version": "TRADING_CALENDAR/1",
            "calendar_id": "cn-holiday-2026",
            "calendar_version": "v1",
            "complete": True,
            "coverage_from_utc": "2026-09-29T00:00:00Z",
            "coverage_to_utc": "2026-10-10T00:00:00Z",
            "contracts": [
                {
                    "contract_id": "SHFE.au2702",
                    "sessions": [
                        {
                            "session_id": "pre-hol-day",
                            "trading_day": "2026-09-30",
                            "open_utc": "2026-09-30T01:00:00Z",
                            "close_utc": "2026-09-30T07:00:00Z",
                            "is_opening_session": True,
                            "force_close_at_end": True,
                        },
                        {
                            "session_id": "post-hol-day",
                            "trading_day": "2026-10-08",
                            "open_utc": "2026-10-08T01:00:00Z",
                            "close_utc": "2026-10-08T07:00:00Z",
                            "is_opening_session": True,
                            "force_close_at_end": True,
                        },
                    ],
                }
            ],
        }
        wh_cal = TradingCalendar.from_record(record)
        for ts_bj, exp_day, exp_break in [
            (datetime(2026, 9, 30, 10, 0, tzinfo=_BJ), "2026-09-30", False),
            (datetime(2026, 10, 3, 10, 0, tzinfo=_BJ), "2026-10-08", True),
            (datetime(2026, 10, 8, 10, 0, tzinfo=_BJ), "2026-10-08", False),
        ]:
            sw = resolve_session_window("SHFE.au2702", ts_bj, calendar=wh_cal)
            self.assertEqual(sw.trading_day, exp_day)
            self.assertEqual(sw.is_break, exp_break)

        # Cross-check directly against OnlineTrader TradingCalendar when available
        ot_src = Path(os.environ.get("ONLINE_TRADER_ROOT", r"E:\online-trader")) / "src"
        if ot_src.exists():
            if str(ot_src) not in sys.path:
                sys.path.append(str(ot_src))
            from online_trader.scheduling.calendar import TradingCalendar as OTCalendar

            ot_cal = OTCalendar.from_record(record)
            for utc_z in ("2026-09-30T02:00:00Z", "2026-10-03T02:00:00Z", "2026-10-08T02:00:00Z"):
                q_wh = wh_cal.query("SHFE.au2702", utc_z)
                q_ot = ot_cal.query("SHFE.au2702", utc_z)
                self.assertEqual(q_wh["is_trading"], q_ot["is_trading"])
                self.assertEqual(q_wh["trading_day"], q_ot["trading_day"])


class _BatchFeed:
    def __init__(self, batches: list[list]) -> None:
        self._batches = list(batches)

    def start(self, _contracts) -> None:
        return None

    def poll_supervision(self) -> None:
        return None

    def drain_snapshots(self) -> list:
        return self._batches.pop(0) if self._batches else []

    def status(self) -> dict:
        return {"state": "CONNECTED"}

    def close(self) -> None:
        return None


class Fix06ClockTaskNoStaleEntryTests(unittest.TestCase):
    """FIX-06: Clock tasks without a fresh tick must never open new positions or consume signal bars."""

    def test_stale_clock_task_flattening_does_not_open_or_consume_bar_and_fresh_tick_resumes(self) -> None:
        bridge = MockBridge(auto_fill=False)
        bridge.connect()
        # Submit a resting order on A and cancel it externally on broker so reconcile clears pending_order -> flat
        res_open = bridge.submit_order(
            OrderIntent(
                contract="SHFE.rb2701",
                side="BUY",
                offset="OPEN",
                quantity=1,
                price_type="LIMIT",
                price="3520",
                client_order_id="cli-stale-a",
            )
        )
        assert res_open.order_id is not None
        bridge.cancel_order(res_open.order_id)
        bridge.auto_fill = True

        # Cached snapshot on A triggers LONG entry (day_low=3500, open_offset=20 -> 3520 <= last=3520)
        cached_a = _make_quote("SHFE.rb2701", 3520.0, time_str="10:05:00", day="20261218")
        tick_b = _make_quote("DCE.y2701", 8000.0, time_str="10:05:10", day="20261218")
        fresh_a = _make_quote("SHFE.rb2701", 3520.0, time_str="10:05:20", day="20261218")

        feed = _BatchFeed([[tick_b], [fresh_a]])
        symbols = [
            {
                "name": "螺纹钢",
                "contract_id": "SHFE.rb2701",
                "tick_size": "1",
                "multiplier": "10",
                "open_offset": "20",
                "stop_offset": "10",
                "profit_offset": "30",
                "order_volume": 1,
                "enabled": True,
            },
            {
                "name": "豆油",
                "contract_id": "DCE.y2701",
                "tick_size": "2",
                "multiplier": "10",
                "open_offset": "500",
                "stop_offset": "100",
                "profit_offset": "200",
                "order_volume": 1,
                "enabled": True,
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            runner = MultiSymbolRunner(
                symbols=symbols,
                settings={
                    "pending_cancel_seconds": 60,
                    "block_trading_breaks": False,
                    "geometry_filter_enabled": False,
                    "morning_open_gap_block_enabled": False,
                },
                bridge=bridge,
                market_feed=feed,
                state_path=Path(tmp) / "state.json",
            )
            runner._last_snapshots["SHFE.rb2701"] = cached_a
            runner.state_by_symbol["SHFE.rb2701"]["pending_order"] = {
                "order_id": res_open.order_id,
                "native_id": res_open.order_id,
                "client_order_id": "cli-stale-a",
                "effect": "OPEN",
                "direction": "LONG",
                "original_qty": 1,
                "filled_qty": 0,
                "submitted_at": time.time() - 120.0,
                "send_state": "NATIVE_SEEN",
                "broker_state": "ALIVE",
            }
            initial_intents = len(bridge.submitted_intents)

            # Step 1: B streams, A has NO fresh tick -> clock task reconciles A to flat, MUST NOT open or consume bar
            events1 = runner.step(now=datetime(2026, 12, 18, 10, 5, 10, tzinfo=_BJ))
            ev_a1 = next(e for e in events1 if e["contract_id"] == "SHFE.rb2701")
            self.assertEqual(ev_a1["outcome"]["decision"]["reason"], "CLOCK_TASK_NO_FRESH_TICK")
            self.assertEqual(len(bridge.submitted_intents), initial_intents)
            self.assertIsNone(runner.state_by_symbol["SHFE.rb2701"]["last_signal_bar"])

            # Clear reject cooldown from canceled open so Step 2 tests fresh-tick recovery cleanly
            runner.state_by_symbol["SHFE.rb2701"]["reject_cooldown_until"] = 0.0

            # Step 2: A receives a fresh tick in the SAME minute -> normal entry now triggers!
            events2 = runner.step(now=datetime(2026, 12, 18, 10, 5, 20, tzinfo=_BJ))
            ev_a2 = next(e for e in events2 if e["contract_id"] == "SHFE.rb2701")
            self.assertEqual(ev_a2["outcome"]["decision"]["reason"], "NORMAL_ENTRY")
            self.assertEqual(len(bridge.submitted_intents), initial_intents + 1)

    def test_stale_clock_task_after_position_flattens_blocks_new_open_and_preserves_scheduled_close(self) -> None:
        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        # A's broker position is already flat, while local state thinks A had an exit_retry pending
        cached_a = _make_quote("SHFE.rb2701", 3520.0, time_str="10:05:00", day="20261218")
        tick_b = _make_quote("DCE.y2701", 8000.0, time_str="10:05:10", day="20261218")
        feed = _BatchFeed([[tick_b]])
        symbols = [
            {
                "name": "螺纹钢",
                "contract_id": "SHFE.rb2701",
                "tick_size": "1",
                "multiplier": "10",
                "open_offset": "20",
                "stop_offset": "10",
                "profit_offset": "30",
                "order_volume": 1,
                "enabled": True,
            },
            {
                "name": "豆油",
                "contract_id": "DCE.y2701",
                "tick_size": "2",
                "multiplier": "10",
                "open_offset": "500",
                "stop_offset": "100",
                "profit_offset": "200",
                "order_volume": 1,
                "enabled": True,
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            runner = MultiSymbolRunner(
                symbols=symbols,
                settings={
                    "block_trading_breaks": False,
                    "geometry_filter_enabled": False,
                    "morning_open_gap_block_enabled": False,
                },
                bridge=bridge,
                market_feed=feed,
                state_path=Path(tmp) / "state.json",
            )
            runner._last_snapshots["SHFE.rb2701"] = cached_a
            runner.state_by_symbol["SHFE.rb2701"]["position"] = {
                "direction": "LONG",
                "owned": 1,
                "theory": "3500",
                "stop": "10",
                "profit": "30",
                "peak": "0",
                "protected": False,
                "half_stage": 0,
                "exit_target": 0,
            }
            events1 = runner.step(now=datetime(2026, 12, 18, 10, 5, 10, tzinfo=_BJ))
            ev_a1 = next(e for e in events1 if e["contract_id"] == "SHFE.rb2701")
            self.assertEqual(ev_a1["outcome"]["decision"]["reason"], "HOLD_POS_ABSENT_CONFIRMING")
            self.assertEqual(len(bridge.submitted_intents), 0)

            events2 = runner.step(now=datetime(2026, 12, 18, 10, 5, 12, tzinfo=_BJ))
            ev_a = next(e for e in events2 if e["contract_id"] == "SHFE.rb2701")
            self.assertEqual(ev_a["outcome"]["decision"]["reason"], "CLOCK_TASK_NO_FRESH_TICK")
            self.assertEqual(len(bridge.submitted_intents), 0)
            self.assertIsNone(runner.state_by_symbol["SHFE.rb2701"]["last_signal_bar"])


class Fix07SafeShutdownTests(unittest.TestCase):
    """FIX-07: Watchdog & Workbench thread exit checks, no duplicate watchdog, deferred close completion."""

    def test_watchdog_stop_timeout_keeps_thread_ref_and_prevents_duplicate_start(self) -> None:
        bridge = WH6Bridge(
            pid=7001,
            dry_run=True,
            recovery_config=RecoveryConfig(enabled=True, check_interval_seconds=0.2, non_trading_silent=False),
            auto_start_watchdog=False,
        )
        wd = bridge._watchdog
        entered = threading.Event()
        release = threading.Event()

        def _blocking_probe() -> str:
            entered.set()
            release.wait(timeout=3.0)
            return "HEALTHY"

        wd.probe_once = _blocking_probe  # type: ignore[method-assign]
        wd.start()
        first_thread = wd._thread
        self.assertIsNotNone(first_thread)
        self.assertTrue(entered.wait(timeout=1.5))

        try:
            # Stop times out while probe is blocked -> must return False and KEEP thread ref
            stopped = wd.stop(timeout=0.05)
            self.assertFalse(stopped)
            self.assertIs(wd._thread, first_thread)
            self.assertTrue(wd.is_running)

            # Calling start() while old thread is still running MUST NOT spawn a second thread
            wd.start()
            self.assertIs(wd._thread, first_thread)
        finally:
            release.set()

        # Once unblocked, stop() completes cleanly and returns True
        self.assertTrue(wd.stop(timeout=2.0))
        self.assertIsNone(wd._thread)
        self.assertFalse(wd.is_running)

    def test_workbench_close_checks_account_worker_worker_and_watchdog_and_completes_after_unblock(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6.QtCore import QThread
            from PySide6.QtWidgets import QApplication
            from workbench import StrategyWorkbench
        except ImportError:
            self.skipTest("PySide6 is not installed")
            return

        from contracts import load_app_config

        app = QApplication.instance() or QApplication([])
        base_cfg = load_app_config(Path(__file__).resolve().parents[1] / "config" / "runtime.json").config

        class _ClosableBridge(MockBridge):
            def __init__(self, *, disconnect_ok: bool = True) -> None:
                super().__init__(auto_fill=True)
                self.disconnect_ok = disconnect_ok
                self.disconnect_calls = 0
                self.watchdog_stop_calls = 0

            def disconnect(self) -> bool:
                self.disconnect_calls += 1
                if not self.disconnect_ok:
                    return False
                super().disconnect()
                return True

            def stop_watchdog(self) -> bool:
                self.watchdog_stop_calls += 1
                return self.disconnect_ok

        class _BlockingQThread(QThread):
            def __init__(self) -> None:
                super().__init__()
                self.started_evt = threading.Event()
                self.release_evt = threading.Event()
                self.stop_requested = False

            def request_stop(self) -> None:
                self.stop_requested = True

            def run(self) -> None:
                self.started_evt.set()
                self.release_evt.wait(timeout=3.0)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_cfg = Path(tmp) / "symbols_sim.json"
            tmp_cfg.write_text(json.dumps(base_cfg, ensure_ascii=False), encoding="utf-8")

            # Case 1: Account refresh thread times out -> MUST NOT disconnect bridge or accept close yet;
            # after unblocking, deferred close finishes cleanly!
            bridge1 = _ClosableBridge(disconnect_ok=True)
            win1 = StrategyWorkbench(config_path=tmp_cfg, bridge=bridge1, auto_refresh_ms=0)
            win1._close_account_wait_ms = 50
            win1._close_worker_wait_ms = 50
            acct_thread = _BlockingQThread()
            win1._account_worker = acct_thread  # type: ignore[assignment]
            acct_thread.start()
            self.assertTrue(acct_thread.started_evt.wait(timeout=1.0))
            try:
                closed_immediately = win1.close()
                app.processEvents()
                self.assertFalse(closed_immediately, "Window must delay close while account worker is still running")
                self.assertEqual(bridge1.disconnect_calls, 0)
                self.assertTrue(win1._closing_pending)
                self.assertIs(win1._account_worker, acct_thread)
            finally:
                acct_thread.release_evt.set()
                acct_thread.wait(2000)

            # Process finished signal -> deferred close now completes and disconnects bridge
            deadline = time.monotonic() + 1.0
            while bridge1.disconnect_calls == 0 and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.02)
            self.assertGreaterEqual(bridge1.disconnect_calls, 1)
            self.assertFalse(win1._closing_pending)

            # Case 2: Watchdog fails to stop -> window delays close and does NOT report clean exit
            bridge2 = _ClosableBridge(disconnect_ok=False)
            win2 = StrategyWorkbench(config_path=tmp_cfg, bridge=bridge2, auto_refresh_ms=0)
            closed2 = win2.close()
            app.processEvents()
            self.assertFalse(closed2)
            self.assertTrue(win2._closing_pending)
            # Release watchdog block -> retry close succeeds
            bridge2.disconnect_ok = True
            self.assertTrue(win2.close())
            app.processEvents()
            self.assertFalse(win2._closing_pending)


if __name__ == "__main__":
    unittest.main()
