"""Permanent close-reconciliation invariance matrix (3-frame hardened) and A01-A14 + R10 regression tests.

Verifies that across arbitrary 2410/2411/2412 refresh orders, split fills, 2410 gaps,
repeated stale 2410 lag, interleaved manual closes, S06 readback drift, restarts, and
schema v2 migrations, close execution remains strictly invariant and never over-closes.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

_REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT / "src"))

from bridges.mock import MockBridge
from contracts import AccountSnapshot, BridgeError, ExecutionResult, Order, OrderIntent, OrderStatus, Position, Trade
from strategy_core.market.market_data import normalize_ctp_depth
from strategy_core.runtime import MultiSymbolRunner, run_once
from strategy_core.runtime.order_dispatch import _dispatch_close, _plan_close_offsets, _submit_order_with_boundary
from strategy_core.state import (
    CURRENT_STATE_SCHEMA_VERSION,
    StateStore,
    StateStoreError,
    default_symbol_state,
    ensure_or_tighten_close_plan,
    evaluate_close_decision,
    get_active_close_plan,
    migrate_state_payload,
    plan_confirmed_filled,
    plan_effective_remaining,
    reconcile_symbol_state,
    record_close_child_progress,
    record_external_reduce,
)

DAY = "2026-12-23"
CID = "SHFE.ru2705"
OTHER_CID = "DCE.y2705"
BASE_SETTINGS = {
    "close_before_seconds": 90,
    "pending_cancel_seconds": 30,
    "exit_retry_cooldown_seconds": 0,
    "half_close_enabled": True,
    "half_stage2": False,
    "max_daily_orders": 200,
    "max_quote_age_seconds": "0",
    "min_days_to_expiry": 0,
}
RU_SPEC = {
    "contract_id": CID,
    "name": "橡胶",
    "exchange": "SHFE",
    "multiplier": "10",
    "tick_size": "5",
    "open_offset": "150",
    "stop_offset": "40",
    "profit_offset": "145",
    "half_close_ratio": "0.5",
    "order_volume": 2,
    "enabled": True,
}
Y_SPEC = {
    "contract_id": OTHER_CID,
    "name": "豆油",
    "exchange": "DCE",
    "multiplier": "10",
    "tick_size": "2",
    "open_offset": "80",
    "stop_offset": "30",
    "profit_offset": "90",
    "half_close_ratio": "0.5",
    "order_volume": 1,
    "enabled": True,
}


def _clock(hms: str, day: str = DAY) -> datetime:
    return datetime.fromisoformat(f"{day}T{hms}+08:00")


T0 = _clock("09:51:10")


def _quote(dt: datetime, price: float = 20085, *, cid: str = CID, day: str | None = None):
    exch, inst = cid.split(".", 1)
    tick_sz = "5" if cid == CID else "2"
    raw = {
        "InstrumentID": inst,
        "ExchangeID": exch,
        "ActionDay": dt.strftime("%Y%m%d"),
        "TradingDay": (day or dt.date().isoformat()).replace("-", ""),
        "UpdateTime": dt.strftime("%H:%M:%S"),
        "UpdateMillisec": 0,
        "LastPrice": price,
        "BidPrice1": price - float(tick_sz),
        "AskPrice1": price,
        "OpenPrice": price,
        "HighestPrice": price + 50,
        "LowestPrice": price - 50,
        "LowerLimitPrice": price - 2000,
        "UpperLimitPrice": price + 2000,
    }
    return normalize_ctp_depth(
        raw,
        contract_id=cid,
        source_epoch=1,
        recv_seq=1,
        received_mono_ns=time.monotonic_ns(),
        tick_size=tick_sz,
    )


def _pos_state(qty: int, *, direction: str = "LONG", exit_target: int | None = None) -> dict:
    return {
        "direction": direction,
        "actual_qty": qty,
        "target_max_qty": qty,
        "theory": "20150",
        "stop": "40",
        "profit": "145",
        "peak": "0",
        "protected": False,
        "half_stage": 0,
        "exit_target": exit_target,
    }


class _Feed:
    def __init__(self) -> None:
        self.batch: list = []

    def drain_snapshots(self) -> list:
        out, self.batch = self.batch, []
        return out

    def poll_supervision(self) -> None:
        pass

    def close(self) -> None:
        pass

    def status(self) -> dict:
        return {"state": "READY"}


class CloseReconciliationInvarianceTests(unittest.TestCase):
    def _make_runner(
        self,
        qty: int,
        *,
        other_specs: tuple[dict, ...] = (),
        settings: dict | None = None,
        state_path: Path | None = None,
        auto_fill: bool = False,
        bridge: MockBridge | None = None,
    ):
        tmp = Path(self.enterContext(TemporaryDirectory())) if state_path is None else state_path.parent
        spath = state_path or (tmp / "state.json")
        b = bridge or MockBridge(auto_fill=auto_fill)
        if bridge is None:
            b.connect()
            if qty > 0:
                b.seed_position(CID, "LONG", today_qty=qty, avg_price="20150")
        feed = _Feed()
        runner = MultiSymbolRunner(
            symbols=[dict(RU_SPEC), *(dict(s) for s in other_specs)],
            settings=BASE_SETTINGS | (settings or {}),
            bridge=b,
            market_feed=feed,
            state_path=spath,
        )
        st = runner.state_by_symbol[CID]
        if state_path is None:
            st.update(trading_day=DAY, position=_pos_state(qty) if qty > 0 else None)
            st["position_cycle_id"] = "cycle-inv"
            st["last_open_target"] = {
                "direction": "LONG",
                "theory": "20150",
                "profit": "145",
                "stop": "40",
                "quantity": qty,
            }
        return runner, b, feed, st, spath

    def _step(self, runner: MultiSymbolRunner, feed: _Feed, when: datetime, snaps=None, *, cid: str = CID) -> list[str]:
        if snaps is None:
            feed.batch = []
        elif isinstance(snaps, list):
            feed.batch = snaps
        else:
            feed.batch = [snaps]
        runner._last_pending_reconcile_mono = -10.0
        with patch("time.time", return_value=when.timestamp()):
            events = runner.step(now=when)
        return [e["outcome"]["decision"]["reason"] for e in events if e["contract_id"] == cid]

    # ------------------------------------------------------------------
    # Full hardened 150-case matrix (3 trailing stabilized frames + target_max_qty
    # + same_dir_excess_confirm_count == 0 + follow-up real stop-loss check)
    # ------------------------------------------------------------------
    def test_hardened_150_case_refresh_order_invariance_matrix(self) -> None:
        modes = ("sync", "position_first", "order_first", "trade_first", "gap", "lag_repeat")
        for split in (False, True):
            for mode in modes:
                for size in range(3 if split else 2, 15):
                    with self.subTest(split=split, mode=mode, size=size):
                        runner, b, feed, st, _ = self._make_runner(
                            size,
                            other_specs=(Y_SPEC,) if mode == "gap" else (),
                        )
                        if mode == "gap":
                            b.seed_position(OTHER_CID, "LONG", today_qty=1, avg_price="8000")
                            runner.state_by_symbol[OTHER_CID].update(
                                trading_day=DAY,
                                position={
                                    **_pos_state(1),
                                    "theory": "8000",
                                    "stop": "30",
                                    "profit": "90",
                                },
                            )
                        self._step(runner, feed, T0, _quote(T0, 20225))
                        target = st["position"]["exit_target"]
                        close_qty = size - target
                        self.assertTrue(0 < target < size)
                        self.assertEqual([i.quantity for i in b.submitted_intents], [close_qty])
                        oid = b.get_orders()[0].order_id
                        sec = 0

                        def observe(pos_snap, order_snap, trade_snap=None) -> None:
                            nonlocal sec
                            sec += 1
                            dt = T0 + timedelta(seconds=sec)
                            s = b.get_account()
                            positions = (
                                pos_snap.positions
                                if pos_snap is not None
                                else [p for p in s.positions if p.contract != CID]
                            )
                            trades = (
                                None
                                if trade_snap is None
                                else [
                                    replace(t, trade_id=f"t{i}", traded_at=T0.isoformat())
                                    for i, t in enumerate(trade_snap.trades, 1)
                                ]
                            )
                            snap = replace(
                                s,
                                positions=positions,
                                orders=order_snap.orders,
                                trades=trades,
                                extra=s.extra | {"trades_complete": trades is not None, "orders_filter_mode": "ALL"},
                            )
                            with patch.object(b, "get_account", return_value=snap):
                                self._step(runner, feed, dt, _quote(dt, 20225))

                        if split:
                            b.fill_order(oid, fill_qty=close_qty - 1, fill_price="20225")
                            partial = b.get_account()
                            observe(partial, partial)
                        before = b.get_account()
                        b.fill_order(oid, fill_qty=1 if split else close_qty, fill_price="20225")
                        after = b.get_account()
                        if mode == "position_first":
                            observe(after, before)
                        elif mode == "order_first":
                            observe(before, after)
                        elif mode == "trade_first":
                            observe(before, before, after)
                        elif mode == "gap":
                            observe(None, after)
                        elif mode == "lag_repeat":
                            observe(before, after)
                            observe(before, after)
                        # 3 stabilized frames (catches 2-frame same_dir_excess corruption on 5,9,13 & split 4..14)
                        for _ in range(3):
                            observe(after, after, after if mode == "trade_first" else None)

                        self.assertIsNotNone(st["position"])
                        self.assertEqual(st["position"]["actual_qty"], target)
                        self.assertEqual(st["position"]["target_max_qty"], target)
                        self.assertEqual(int(st.get("same_dir_excess_confirm_count") or 0), 0)
                        self.assertEqual([i.quantity for i in b.submitted_intents], [close_qty])
                        self.assertIsNone(st.get("pending_order"))

                        # Follow-up real STOP_LOSS must close the exact remaining target lots cleanly.
                        if size in {2, 3, 5}:
                            sec += 2
                            dt_stop = T0 + timedelta(seconds=sec)
                            reasons = self._step(runner, feed, dt_stop, _quote(dt_stop, 20085))
                            self.assertIn("STOP_LOSS", reasons)
                            self.assertEqual([i.quantity for i in b.submitted_intents], [close_qty, target])

    # ------------------------------------------------------------------
    # A01: Same fill across 2411, 2412, sync response, and cancel response counts once
    # ------------------------------------------------------------------
    def test_a01_same_fill_across_multiple_sources_advances_once(self) -> None:
        st = default_symbol_state()
        st["trading_day"] = DAY
        st["position"] = _pos_state(10, exit_target=5)
        st["position_cycle_id"] = "cyc-a01"
        plan = ensure_or_tighten_close_plan(
            st, direction="LONG", target_qty=5, reason="PARTIAL_STAGE_1", observed_pos_qty=10
        )
        # 1) 2411 reports 2 filled
        record_close_child_progress(
            st,
            direction="LONG",
            child_order_id="c1",
            order_id="ORD-1",
            trading_day=DAY,
            observed_filled=2,
            original_qty=5,
            terminal=False,
            plan_id=plan["plan_id"],
        )
        # 2) 2412 trades report two 1-lot fills for ORD-1
        acct_trades = AccountSnapshot(
            captured_at=T0.isoformat(),
            positions=[
                Position(contract=CID, direction="LONG", today_qty=8, yesterday_qty=0, total_qty=8, available_qty=5)
            ],
            orders=[
                Order(
                    order_id="ORD-1",
                    contract=CID,
                    side="SELL",
                    offset="CLOSE_TODAY",
                    quantity=5,
                    filled_quantity=2,
                    status=OrderStatus.PARTIAL,
                )
            ],
            trades=[
                Trade(
                    trade_id="TRD-1",
                    order_id="ORD-1",
                    contract=CID,
                    side="SELL",
                    offset="CLOSE_TODAY",
                    quantity=1,
                    price=Decimal("20225"),
                    traded_at=T0.isoformat(),
                ),
                Trade(
                    trade_id="TRD-2",
                    order_id="ORD-1",
                    contract=CID,
                    side="SELL",
                    offset="CLOSE_TODAY",
                    quantity=1,
                    price=Decimal("20225"),
                    traded_at=T0.isoformat(),
                ),
            ],
            extra={"positions_complete": True, "orders_complete": True, "trades_complete": True, "captured_mono": 10.0},
        )
        reconcile_symbol_state(st, CID, acct_trades, trading_day=DAY)
        # 3) Cancel response repeats filled=2
        record_close_child_progress(
            st,
            direction="LONG",
            child_order_id="c1",
            order_id="ORD-1",
            trading_day=DAY,
            observed_filled=2,
            original_qty=5,
            terminal=True,
            terminal_status=OrderStatus.CANCELED.value,
            plan_id=plan["plan_id"],
        )
        self.assertEqual(plan_confirmed_filled(plan), 2)
        self.assertEqual(plan_effective_remaining(plan), 8)
        dec = evaluate_close_decision(
            st, contract_id=CID, direction="LONG", trading_day=DAY, account=replace(acct_trades, orders=[])
        )
        self.assertEqual((dec.gross_qty, dec.limit_qty), (3, 3))

    # ------------------------------------------------------------------
    # A02: 10 -> 5, A1 fills 2 then cancels 3, re-dispatch <= 3 (invariant across restart)
    # ------------------------------------------------------------------
    def test_a02_partial_fill_cancel_redispatch_and_restart_invariance(self) -> None:
        runner, b, feed, st, spath = self._make_runner(10)
        self._step(runner, feed, T0, _quote(T0, 20225))
        self.assertEqual([i.quantity for i in b.submitted_intents], [5])
        oid1 = b.get_orders()[0].order_id
        b.fill_order(oid1, fill_qty=2, fill_price="20225")
        b.cancel_order(oid1)
        self._step(runner, feed, T0 + timedelta(seconds=2), _quote(T0 + timedelta(seconds=2), 20225))
        # A1 terminal CANCELED with 2 filled -> EXIT_RETRY dispatches A2 for at most 3 lots
        self.assertEqual([i.quantity for i in b.submitted_intents], [5, 3])
        oid2 = b.get_orders()[-1].order_id
        runner.store.save(runner.state_by_symbol)

        # Simulate process restart loading persisted v2 state while A2 is active
        runner2, _b2, feed2, st2, _ = self._make_runner(10, state_path=spath, bridge=b)
        self._step(runner2, feed2, T0 + timedelta(seconds=4), _quote(T0 + timedelta(seconds=4), 20225))
        # A2 still active -> no 3rd order
        self.assertEqual([i.quantity for i in b.submitted_intents], [5, 3])
        # A2 fills 3 -> total F == 5 -> satisfied even if 2410 lags at 8
        stale_before = b.get_account()
        b.fill_order(oid2, fill_qty=3, fill_price="20225")
        after = b.get_account()
        lag_snap = replace(after, positions=stale_before.positions)
        with patch.object(b, "get_account", return_value=lag_snap):
            self._step(runner2, feed2, T0 + timedelta(seconds=6), _quote(T0 + timedelta(seconds=6), 20225))
            self._step(runner2, feed2, T0 + timedelta(seconds=8), _quote(T0 + timedelta(seconds=8), 20225))
        self.assertEqual([i.quantity for i in b.submitted_intents], [5, 3])
        self.assertEqual(plan_confirmed_filled(get_active_close_plan(st2)), 5)
        self.assertEqual(plan_effective_remaining(get_active_close_plan(st2)), 5)

    # ------------------------------------------------------------------
    # A03 & A04: 2411 missing + 2412 proves 14-lot full close with residual 3 -> hold;
    # then verified new 3-lot OPEN (with 1 active close order) converges net 2 lots.
    # ------------------------------------------------------------------
    def test_a03_a04_trades_only_full_close_residual_hold_then_verified_new_open_converges_net(self) -> None:
        runner, b, feed, st, _ = self._make_runner(14)
        self._step(runner, feed, T0, _quote(T0, 20085))
        self.assertEqual([i.quantity for i in b.submitted_intents], [14])
        oid = b.get_orders()[0].order_id
        old_pos = b.get_positions()[0]
        b.fill_order(oid, fill_qty=14, fill_price="20085")
        residual = replace(old_pos, total_qty=3, today_qty=3, available_qty=3, today_available_qty=3)
        trd_close = Trade(
            trade_id="TRD-FULL-14",
            order_id=oid,
            contract=CID,
            side="SELL",
            offset="CLOSE_TODAY",
            quantity=14,
            price=Decimal("20085"),
            traded_at=T0.isoformat(),
        )
        # 2411 omits the filled order, 2412 proves 14 filled, 2410 still shows residual 3
        snap_a03 = AccountSnapshot(
            captured_at=T0.isoformat(),
            positions=[residual],
            orders=[],
            trades=[trd_close],
            extra={
                "positions_complete": True,
                "orders_complete": True,
                "trades_complete": True,
                "orders_filter_mode": "ALL",
                "captured_mono": 100.0,
            },
        )
        with patch.object(b, "get_account", return_value=snap_a03):
            r1 = self._step(runner, feed, T0 + timedelta(seconds=2), _quote(T0 + timedelta(seconds=2), 20085))
        self.assertEqual(r1, ["HOLD_CLOSE_RESIDUAL_CONFLICT"])
        self.assertIsNone(st.get("pending_order"))
        # Repeating same residual stays held (A03)
        with patch.object(
            b, "get_account", return_value=replace(snap_a03, extra=snap_a03.extra | {"captured_mono": 102.0})
        ):
            r2 = self._step(runner, feed, T0 + timedelta(seconds=4), _quote(T0 + timedelta(seconds=4), 20085))
        self.assertEqual(r2, ["HOLD_CLOSE_RESIDUAL_CONFLICT"])
        self.assertEqual([i.quantity for i in b.submitted_intents], [14])

        # A04: Verified new 3-lot OPEN trade arrives + 1 active close order already working -> net converge 2 lots!
        trd_new_open = Trade(
            trade_id="TRD-NEW-OPEN-3",
            order_id="ORD-EXT-OPEN",
            contract=CID,
            side="BUY",
            offset="OPEN",
            quantity=3,
            price=Decimal("20090"),
            traded_at=(T0 + timedelta(seconds=5)).isoformat(),
        )
        existing_close_1 = Order(
            order_id="ORD-EXT-CLOSE-1",
            contract=CID,
            side="SELL",
            offset="CLOSE_TODAY",
            quantity=1,
            filled_quantity=0,
            status=OrderStatus.SUBMITTED,
        )
        snap_a04 = AccountSnapshot(
            captured_at=(T0 + timedelta(seconds=6)).isoformat(),
            positions=[replace(residual, available_qty=2, today_available_qty=2)],
            orders=[existing_close_1],
            trades=[trd_close, trd_new_open],
            extra={
                "positions_complete": True,
                "orders_complete": True,
                "trades_complete": True,
                "orders_filter_mode": "ALL",
                "captured_mono": 106.0,
            },
        )
        with patch.object(b, "get_account", return_value=snap_a04):
            r3 = self._step(runner, feed, T0 + timedelta(seconds=6))
        self.assertEqual(r3, ["CONVERGE_EXCESS_POS"])
        self.assertEqual([i.quantity for i in b.submitted_intents], [14, 2])

    # ------------------------------------------------------------------
    # A05: Tickless 2410 gap -> 2410 recovers while 2411 fails -> gap again -> recovers
    # ------------------------------------------------------------------
    def test_a05_tickless_intermediate_position_recovery_with_orders_failed_resets_absent_counter(self) -> None:
        runner, b, feed, st, _ = self._make_runner(2)
        real_pos = b.get_positions()

        def _snap(has_pos: bool, orders_ok: bool, mono: float) -> AccountSnapshot:
            return AccountSnapshot(
                captured_at=T0.isoformat(),
                positions=real_pos if has_pos else [],
                orders=[] if orders_ok else None,
                extra={
                    "positions_complete": True,
                    "orders_complete": orders_ok,
                    "orders_filter_mode": "ALL",
                    "captured_mono": mono,
                },
            )

        # 1) Gap (count=1/2)
        with patch.object(b, "get_account", return_value=_snap(False, True, 1.0)):
            self._step(runner, feed, T0 + timedelta(seconds=2))
        self.assertEqual(st.get("pos_absent_confirm_count"), 1)
        self.assertIsNotNone(st["position"])
        # 2) 2410 recovers while 2411 fails -> MUST still schedule due_contract and reset absent count to 0!
        with patch.object(b, "get_account", return_value=_snap(True, False, 2.0)):
            self._step(runner, feed, T0 + timedelta(seconds=4))
        self.assertEqual(st.get("pos_absent_confirm_count"), 0)
        self.assertIsNotNone(st["position"])
        # 3) Gap again (count=1/2, NOT 2/2!)
        with patch.object(b, "get_account", return_value=_snap(False, True, 3.0)):
            self._step(runner, feed, T0 + timedelta(seconds=6))
        self.assertEqual(st.get("pos_absent_confirm_count"), 1)
        self.assertIsNotNone(st["position"])
        # 4) Recover
        with patch.object(b, "get_account", return_value=_snap(True, True, 4.0)):
            self._step(runner, feed, T0 + timedelta(seconds=8))
        self.assertEqual(st.get("pos_absent_confirm_count"), 0)
        self.assertEqual(st["position"]["actual_qty"], 2)
        self.assertEqual(b.submitted_intents, [])

    # ------------------------------------------------------------------
    # A06: Identity conflict detected even when 2410 unavailable, persists on empty 2411
    # ------------------------------------------------------------------
    def test_a06_identity_conflict_detected_without_positions_and_persists_when_row_vanishes(self) -> None:
        st = default_symbol_state()
        st["trading_day"] = DAY
        st["pending_order"] = {
            "order_id": "ORD-CONFLICT-1",
            "native_id": "ORD-CONFLICT-1",
            "client_order_id": "cli-c1",
            "effect": "OPEN",
            "direction": "LONG",
            "original_qty": 1,
            "filled_qty": 0,
            "status": "SUBMITTED",
            "send_state": "NATIVE_SEEN",
            "trading_day": "2026-12-22",
            "submitted_at": T0.timestamp() - 120.0,
        }
        wrong_order = Order(
            order_id="ORD-CONFLICT-1",
            contract=OTHER_CID,
            side="BUY",
            offset="OPEN",
            quantity=2,
            filled_quantity=2,
            status=OrderStatus.FILLED,
        )
        # 2410 unavailable, 2411 shows wrong-contract order with same ID
        snap1 = AccountSnapshot(
            captured_at=T0.isoformat(),
            positions=None,
            orders=[wrong_order],
            extra={"positions_complete": False, "orders_complete": True, "captured_mono": 10.0},
        )
        warns1 = reconcile_symbol_state(st, CID, snap1, trading_day=DAY)
        self.assertTrue(any(w.startswith("ORDER_ID_IDENTITY_CONFLICT:") for w in warns1))
        self.assertTrue(st["pending_order"].get("identity_conflict"))
        self.assertEqual(len(st["fills"]), 0)

        # Next round: conflicting row disappears from 2411 -> conflict MUST NOT be cleared!
        snap2 = AccountSnapshot(
            captured_at=(T0 + timedelta(seconds=2)).isoformat(),
            positions=[],
            orders=[],
            extra={
                "positions_complete": True,
                "orders_complete": True,
                "orders_filter_mode": "ALL",
                "captured_mono": 12.0,
            },
        )
        reconcile_symbol_state(st, CID, snap2, trading_day=DAY)
        self.assertIsNotNone(st["pending_order"])
        self.assertTrue(st["pending_order"].get("identity_conflict"))

    # ------------------------------------------------------------------
    # A07: Stop-loss triggers while partial-close child is active + conflict frame 0 -> T=0 sticks on rebound
    # ------------------------------------------------------------------
    def test_a07_stop_loss_during_conflict_zero_locks_target_zero_even_after_price_rebound(self) -> None:
        runner, b, feed, st, _ = self._make_runner(10)
        # Stage 1 partial close 10 -> 5
        self._step(runner, feed, T0, _quote(T0, 20225))
        oid1 = b.get_orders()[0].order_id
        b.fill_order(oid1, fill_qty=2, fill_price="20225")
        b.cancel_order(oid1)
        # Reconcile A1 terminal (F=2, E=8) with conflicting 2410=0 (simulate positions suspect/unavailable)
        snap_zero = AccountSnapshot(
            captured_at=(T0 + timedelta(seconds=2)).isoformat(),
            positions=[
                Position(contract=CID, direction="LONG", today_qty=0, yesterday_qty=0, total_qty=0, available_qty=0)
            ],
            orders=b.get_orders(),
            extra={"positions_complete": True, "orders_complete": True, "captured_mono": 20.0},
        )
        with patch.object(b, "get_account", return_value=snap_zero):
            # Stop loss price 20085 hits while 2410 reports 0 (conflict with E=8) -> protect() MUST record T=0!
            self._step(runner, feed, T0 + timedelta(seconds=2), _quote(T0 + timedelta(seconds=2), 20085))
        self.assertEqual(st["position"]["exit_target"], 0)
        self.assertEqual(get_active_close_plan(st)["target_qty"], 0)
        # Price rebounds back to 20200 and 2410 recovers to 8 -> must still close all 8 remaining lots!
        self._step(runner, feed, T0 + timedelta(seconds=4), _quote(T0 + timedelta(seconds=4), 20200))
        self.assertEqual([i.quantity for i in b.submitted_intents], [5, 8])

    # ------------------------------------------------------------------
    # A08 + R10: Unbooked manual close + subsequent child lag_repeat MUST NOT over-close!
    # ------------------------------------------------------------------
    def test_a08_r10_unbooked_manual_close_plus_lag_repeat_does_not_over_close(self) -> None:
        runner, b, feed, st, _ = self._make_runner(10)
        # 1) Stage 1: B=10, T=5 -> sends A1=5
        self._step(runner, feed, T0, _quote(T0, 20225))
        oid1 = b.get_orders()[0].order_id
        # A1 fills 2, canceled 3 (broker pos becomes 8)
        b.fill_order(oid1, fill_qty=2, fill_price="20225")
        b.cancel_order(oid1)
        # Simultaneously user manually closes 2 lots (broker pos becomes 6), 2412 NOT polled yet!
        b.seed_position(CID, "LONG", today_qty=6, avg_price="20150")
        # 2) Step: sees A1 canceled (F=2) and 2410=6 -> dispatches A2 for ONLY 1 lot!
        self._step(runner, feed, T0 + timedelta(seconds=2), _quote(T0 + timedelta(seconds=2), 20225))
        self.assertEqual([i.quantity for i in b.submitted_intents], [5, 1])
        oid2 = b.get_orders()[-1].order_id
        before_a2_fill = b.get_account()
        # 3) A2 fills 1 lot (true broker pos is now 5 == T!), but 2410 LAGS at 6 for two rounds!
        b.fill_order(oid2, fill_qty=1, fill_price="20225")
        after_a2_fill = b.get_account()
        lag_snap = replace(after_a2_fill, positions=before_a2_fill.positions)
        with patch.object(b, "get_account", return_value=lag_snap):
            self._step(runner, feed, T0 + timedelta(seconds=4), _quote(T0 + timedelta(seconds=4), 20225))
            self._step(runner, feed, T0 + timedelta(seconds=6), _quote(T0 + timedelta(seconds=6), 20225))
        # Must NOT send A3=1!
        self.assertEqual([i.quantity for i in b.submitted_intents], [5, 1])
        # Late 2412 detail for the 2-lot manual close arrives -> replaces inferred X without double-counting!
        ext_trd = Trade(
            trade_id="TRD-MANUAL-2",
            order_id="ORD-MANUAL-EXT",
            contract=CID,
            side="SELL",
            offset="CLOSE_TODAY",
            quantity=2,
            price=Decimal("20225"),
            traded_at=T0.isoformat(),
        )
        snap_with_ext = replace(
            after_a2_fill,
            trades=[ext_trd],
            extra=after_a2_fill.extra | {"trades_complete": True, "captured_mono": 200.0},
        )
        with patch.object(b, "get_account", return_value=snap_with_ext):
            self._step(runner, feed, T0 + timedelta(seconds=8), _quote(T0 + timedelta(seconds=8), 20225))
        plan = get_active_close_plan(st)
        self.assertEqual(plan["external_reduce_qty"], 2)
        self.assertEqual(plan["external_reduce_inferred_qty"], 0)
        self.assertEqual(plan_effective_remaining(plan), 5)
        self.assertEqual([i.quantity for i in b.submitted_intents], [5, 1])

    # ------------------------------------------------------------------
    # A09: Mixed today/yesterday, available < total, 2410 ahead of fills fallback capped by N,
    # WH6 single button merge, and 2412 ahead of 2411 (F + R <= orig)
    # ------------------------------------------------------------------
    def test_a09_close_routes_fallback_upper_bound_and_2412_ahead_reservation_dedup(self) -> None:
        st = default_symbol_state()
        st["trading_day"] = DAY
        st["position"] = _pos_state(6, exit_target=0)
        st["position_cycle_id"] = "cyc-a09"
        # fills still show 6 today, while 2410 already dropped to 4 (2 today, 2 yesterday) with today_available=0, avail=2
        st["fills"] = [
            {
                "event_seq": 1,
                "contract_id": CID,
                "direction": "LONG",
                "trading_day": DAY,
                "quantity": 6,
                "effect": "OPEN",
                "trade_key": "t-open",
                "position_cycle_id": "cyc-a09",
            }
        ]
        acct = AccountSnapshot(
            captured_at=T0.isoformat(),
            positions=[
                Position(
                    contract=CID,
                    direction="LONG",
                    today_qty=2,
                    yesterday_qty=2,
                    total_qty=4,
                    available_qty=2,
                    today_available_qty=0,
                )
            ],
            orders=[],
            extra={"positions_complete": True, "orders_complete": True},
        )
        routes = _plan_close_offsets(
            state=st,
            contract_id=CID,
            direction="LONG",
            trading_day=DAY,
            account=acct,
            close_lots=4,
            max_new_lots=1,  # strict N=1 cap even though avail=2
        )
        self.assertEqual(routes, [("CLOSE", 1)])

        # 2412 ahead of 2411: order A1 (orig=5) shows 0 filled in 2411, but 2 filled in 2412 -> R must be 3 (not 5!)
        plan = ensure_or_tighten_close_plan(st, direction="LONG", target_qty=0, reason="STOP_LOSS", observed_pos_qty=10)
        record_close_child_progress(
            st,
            direction="LONG",
            child_order_id="c-a1",
            order_id="ORD-A1",
            trading_day=DAY,
            observed_filled=2,
            original_qty=5,
            terminal=False,
            plan_id=plan["plan_id"],
        )
        acct_ahead = AccountSnapshot(
            captured_at=T0.isoformat(),
            positions=[
                Position(contract=CID, direction="LONG", today_qty=8, yesterday_qty=0, total_qty=8, available_qty=5)
            ],
            orders=[
                Order(
                    order_id="ORD-A1",
                    contract=CID,
                    side="SELL",
                    offset="CLOSE_TODAY",
                    quantity=5,
                    filled_quantity=0,
                    status=OrderStatus.SUBMITTED,
                )
            ],
            trades=[
                Trade(
                    trade_id="TRD-A1-1",
                    order_id="ORD-A1",
                    contract=CID,
                    side="SELL",
                    offset="CLOSE_TODAY",
                    quantity=2,
                    price=Decimal("20100"),
                    traded_at=T0.isoformat(),
                )
            ],
            extra={"positions_complete": True, "orders_complete": True, "trades_complete": True},
        )
        dec = evaluate_close_decision(st, contract_id=CID, direction="LONG", trading_day=DAY, account=acct_ahead)
        self.assertEqual(dec.confirmed_filled, 2)
        self.assertEqual(dec.reserved_qty, 3)  # F(2) + R(3) == orig(5), never 7!
        self.assertEqual((dec.gross_qty, dec.limit_qty), (8, 5))

    # ------------------------------------------------------------------
    # A10 & A14: Pre-send persist failure rolls back staged child; S06 readback drift aborts pre-send
    # ------------------------------------------------------------------
    def test_a10_a14_presend_save_failure_and_s06_readback_drift_abort_cleanly(self) -> None:
        st = default_symbol_state()
        st["trading_day"] = DAY
        st["position"] = _pos_state(4, exit_target=2)
        st["position_cycle_id"] = "cyc-a10"
        plan = ensure_or_tighten_close_plan(
            st, direction="LONG", target_qty=2, reason="PARTIAL_STAGE_1", observed_pos_qty=4
        )
        acct = AccountSnapshot(
            captured_at=T0.isoformat(),
            positions=[
                Position(contract=CID, direction="LONG", today_qty=4, yesterday_qty=0, total_qty=4, available_qty=4)
            ],
            orders=[],
            extra={"positions_complete": True, "orders_complete": True},
        )

        # 1) Pre-send store save failure -> 0 submitted, child rolled back
        class _FailStore:
            def save(self, _data):
                raise OSError("disk full")

        b = MockBridge(auto_fill=False)
        b.connect()
        intent = OrderIntent(
            contract=CID,
            side="SELL",
            offset="CLOSE_TODAY",
            quantity=2,
            price_type="OPPONENT",
            price=None,
            client_order_id="c-fail-save",
        )
        res = _submit_order_with_boundary(
            state=st,
            intent=intent,
            account=acct,
            bridge=b,
            trading_day=DAY,
            store=_FailStore(),  # type: ignore[arg-type]
            all_states={CID: st},
            plan_id=plan["plan_id"],
            dispatch_pos_qty=4,
        )
        self.assertFalse(res.ok)
        self.assertEqual(b.submitted_intents, [])
        self.assertIsNone(st["pending_order"])
        self.assertEqual(plan["child_orders"], {})

        # 2) S06 readback shows 2410 dropped from 4 to 2 (limit=0 < intent.quantity=2) -> pre-send abort!
        class _S06Bridge(MockBridge):
            def submit_order(self, order_intent, *, before_send_boundary=None, check_execution_allowed=None):
                if before_send_boundary is not None:
                    before_send_boundary({"known_ids": [], "s06_pos_total_qty": 2, "s06_pos_available_qty": 2})
                return super().submit_order(order_intent)

        b_s06 = _S06Bridge(auto_fill=False)
        b_s06.connect()
        intent2 = OrderIntent(
            contract=CID,
            side="SELL",
            offset="CLOSE_TODAY",
            quantity=2,
            price_type="OPPONENT",
            price=None,
            client_order_id="c-s06-abort",
        )
        res2 = _submit_order_with_boundary(
            state=st,
            intent=intent2,
            account=acct,
            bridge=b_s06,
            trading_day=DAY,
            plan_id=plan["plan_id"],
            dispatch_pos_qty=4,
        )
        self.assertFalse(res2.ok)
        self.assertEqual(res2.raw_details.get("error_code"), "E_WH6_PRE_SEND")
        self.assertEqual(b_s06.submitted_intents, [])
        self.assertIsNone(st["pending_order"])
        self.assertEqual(plan["child_orders"], {})

    # ------------------------------------------------------------------
    # A11 & A12: Bound order across day never TTL-expires; single-symbol fault isolates sibling; stop blocks all
    # ------------------------------------------------------------------
    def test_a11_a12_bound_cross_day_no_ttl_and_sibling_contract_isolation(self) -> None:
        runner, b, feed, st, _ = self._make_runner(2, other_specs=(Y_SPEC,))
        b.seed_position(OTHER_CID, "LONG", today_qty=2, avg_price="8000")
        st_y = runner.state_by_symbol[OTHER_CID]
        st_y.update(
            trading_day=DAY,
            position={
                "direction": "LONG",
                "actual_qty": 2,
                "target_max_qty": 2,
                "theory": "8000",
                "stop": "30",
                "profit": "90",
                "peak": "0",
                "protected": False,
                "half_stage": 0,
                "exit_target": None,
            },
        )
        st_y["position_cycle_id"] = "cyc-y"
        # Put CID in a bound cross-day pending state (must NEVER TTL-expire)
        st["pending_order"] = {
            "order_id": "ORD-BOUND-YDAY",
            "native_id": "ORD-BOUND-YDAY",
            "client_order_id": "cli-bound",
            "effect": "REDUCE",
            "direction": "LONG",
            "original_qty": 1,
            "filled_qty": 0,
            "status": "SUBMITTED",
            "send_state": "CALL_RETURNED",
            "trading_day": "2026-12-22",
            "submitted_at": T0.timestamp() - 3600.0,
        }
        # Trigger stop-loss on sibling OTHER_CID (7960 < 8000 - 30) while CID has missing bound pending
        self._step(runner, feed, T0, [_quote(T0, 20150, cid=CID), _quote(T0, 7960, cid=OTHER_CID)], cid=OTHER_CID)
        self._step(
            runner, feed, T0 + timedelta(seconds=2), [_quote(T0 + timedelta(seconds=2), 20150, cid=CID)], cid=CID
        )
        # Bound order on CID stayed pending (not TTL-expired!)
        self.assertIsNotNone(st["pending_order"])
        # Sibling OTHER_CID was NOT frozen and executed its STOP_LOSS cleanly!
        y_intents = [i for i in b.submitted_intents if i.contract == OTHER_CID]
        self.assertEqual([i.quantity for i in y_intents], [2])

    # ------------------------------------------------------------------
    # A13: Schema v0/v1 -> v2 migration, missing baseline -> RECONCILING, future v3 rejected
    # ------------------------------------------------------------------
    def test_a13_schema_v1_to_v2_migration_and_future_version_rejection(self) -> None:
        self.assertEqual(CURRENT_STATE_SCHEMA_VERSION, 2)
        v1_payload = {
            "schema_version": 1,
            "symbols": {
                CID: {
                    "trading_day": DAY,
                    "position": _pos_state(6, exit_target=2),
                    "position_cycle_id": "cyc-v1",
                    "fills": [
                        {
                            "event_seq": 1,
                            "contract_id": CID,
                            "direction": "LONG",
                            "trading_day": DAY,
                            "quantity": 2,
                            "effect": "REDUCE",
                            "trade_key": "ord-OLD-1",
                            "order_id": "OLD-1",
                            "position_cycle_id": "cyc-v1",
                        }
                    ],
                    "pending_order": None,
                },
                OTHER_CID: {
                    "trading_day": DAY,
                    "position": _pos_state(4, exit_target=2),
                    "position_cycle_id": "cyc-v1-y",
                    "fills": [],
                    "pending_order": {
                        "order_id": "ORD-Y-1",
                        "client_order_id": "cli-y1",
                        "effect": "REDUCE",
                        "direction": "LONG",
                        "original_qty": 2,
                        "filled_qty": 1,
                        "base_position_qty": 4,
                        "status": "PARTIAL",
                        "send_state": "NATIVE_SEEN",
                        "trading_day": DAY,
                    },
                },
            },
        }
        ver, migrated = migrate_state_payload(v1_payload)
        self.assertEqual(ver, 2)
        # CID had prior REDUCE fills without a known base_qty -> MUST enter RECONCILING with base_qty=None (never guess!)
        cp_ru = migrated[CID]["close_plan"]
        self.assertIsNotNone(cp_ru)
        self.assertIsNone(cp_ru["base_qty"])
        self.assertEqual(cp_ru["status"], "RECONCILING")
        # OTHER_CID had single pending with base_position_qty=4 and no other reduces -> recovers B=4, F=1!
        cp_y = migrated[OTHER_CID]["close_plan"]
        self.assertIsNotNone(cp_y)
        self.assertEqual(cp_y["base_qty"], 4)
        self.assertEqual(plan_confirmed_filled(cp_y), 1)
        self.assertEqual(plan_effective_remaining(cp_y), 3)

        # Future schema version rejected fail-closed
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "state.json"
            p.write_text(json.dumps({"schema_version": 3, "symbols": {}}), encoding="utf-8")
            with self.assertRaises(StateStoreError):
                StateStore(p).load()


if __name__ == "__main__":
    unittest.main()
