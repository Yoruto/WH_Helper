"""Regression tests for v0.5.0 Batch 5C (S04): E1/E2/E3/E4/E5 fill quantity unification & half-close lag fix."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from bridges.mock import MockBridge
from contracts import AccountSnapshot, ExecutionResult, Order, OrderStatus, Position, Trade
from strategy_core.market.market_data import MarketQuoteSnapshot
from strategy_core.runtime import default_symbol_spec, default_trade_settings, run_once
from strategy_core.scheduling import SessionWindow
from strategy_core.state import StateStore, default_symbol_state
from strategy_core.state.reconcile import reconcile_symbol_state

_BJ = timezone(timedelta(hours=8))
_CID = "SHFE.ao2702"
_DAY = "2026-12-23"


def _ao_spec() -> dict:
    return default_symbol_spec() | {
        "contract_id": _CID,
        "wh6_code": "ao2702",
        "tick_size": "1",
        "multiplier": "20",
        "open_offset": "20",
        "stop_offset": "8",
        "profit_offset": "20",
        "half_close_ratio": "0.5",
        "order_volume": 7,
    }


def _night_session() -> SessionWindow:
    return SessionWindow(_DAY, "2026-12-22T21:00:00+08:00", "2026-12-23T01:00:00+08:00", True, True)


def _ao_quote(dt: datetime, *, last: str = "2657", high: str = "2677", low: str = "2655") -> MarketQuoteSnapshot:
    return MarketQuoteSnapshot(
        contract_id=_CID,
        source="CTP",
        source_instance="test",
        source_epoch=1,
        recv_seq=1,
        trading_day=_DAY,
        session_id="NIGHT",
        source_time_raw=dt.strftime("%Y%m%d|%Y%m%d|%H:%M:%S.000"),
        source_time_utc=dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        source_precision_ns=1_000_000,
        received_mono_ns=1_000_000_000,
        received_utc_ns=int(dt.timestamp() * 1_000_000_000),
        last=last,
        day_high=high,
        day_low=low,
        bid1=last,
        ask1=last,
        tick_size="1",
        lower_limit="2400",
        upper_limit="2900",
        open="2675",
    )


def _partial_open_state(oid: str, *, submitted_at: float) -> dict:
    st = default_symbol_state()
    st["trading_day"] = _DAY
    st["position_cycle_id"] = "cyc-ao-1"
    st["position"] = {
        "direction": "SHORT",
        "actual_qty": 3,
        "target_max_qty": 3,
        "theory": "2657",
        "stop": "8",
        "profit": "20",
        "peak": "0",
        "protected": False,
        "half_stage": 0,
        "exit_target": None,
        "open_aligned_in_2410": True,
        "open_expected_qty": 3,
    }
    st["pending_order"] = {
        "client_order_id": f"cid-{oid}",
        "child_order_id": f"cid-{oid}",
        "order_id": oid,
        "native_id": oid,
        "effect": "OPEN",
        "direction": "SHORT",
        "original_qty": 7,
        "quantity": 7,
        "filled_qty": 3,
        "reported_fill_qty": 3,
        "applied_fill_qty": 3,
        "status": "PARTIAL",
        "send_state": "NATIVE_SEEN",
        "broker_state": "ALIVE",
        "trading_day": _DAY,
        "submitted_at": submitted_at,
        "target": {
            "direction": "SHORT",
            "quantity": 7,
            "theory": "2657",
            "stop": "8",
            "profit": "20",
        },
    }
    st["fills"] = [
        {
            "event_seq": 1,
            "contract_id": _CID,
            "direction": "SHORT",
            "trading_day": _DAY,
            "quantity": 3,
            "effect": "OPEN",
            "trade_key": f"ord-{oid}",
            "managed": True,
            "order_id": oid,
            "offset_kind": "OPEN",
        }
    ]
    st["fill_seq"] = 1
    return st


class TestBatch5CFillQuantityAndHalfClose(unittest.TestCase):
    # ------------------------------------------------------------------
    # E1: Timeout cancel returns FILLED with raw filled_quantity = 7 / None / 3
    # ------------------------------------------------------------------
    def test_e1_cancel_returns_filled_with_lagging_or_blank_qty_never_over_closes(self) -> None:
        t0 = datetime(2026, 12, 22, 23, 21, 3, tzinfo=_BJ)
        t_cancel = t0 + timedelta(seconds=32)

        for label, raw_filled in [("exact_7", 7), ("blank_none", None), ("stale_3", 3)]:
            with self.subTest(raw_filled=label):
                oid = f"MOCK-E1-{label}"
                st = _partial_open_state(oid, submitted_at=t0.timestamp())
                bridge = MockBridge(auto_fill=True, equity=Decimal("1000000"), available=Decimal("850000"))
                bridge.connect()
                bridge.seed_position(_CID, "SHORT", today_qty=7, avg_price=Decimal("2657"))

                def _cancel_filled(_oid: str, _raw=raw_filled, **_kwargs) -> ExecutionResult:
                    details = {"definitely_not_sent": True, "send_possible": False}
                    if _raw is not None:
                        details["filled_quantity"] = _raw
                    return ExecutionResult(
                        ok=False,
                        status=OrderStatus.FILLED,
                        reason="ALREADY_FILLED_BEFORE_CANCEL",
                        order_id=_oid,
                        contract=_CID,
                        raw_details=details,
                    )

                bridge.cancel_order = _cancel_filled  # type: ignore[method-assign]
                settings = default_trade_settings() | {"pending_cancel_seconds": 30, "half_close_enabled": False}
                spec = _ao_spec()

                # Frame at +32s: 2411 still shows PARTIAL 3 while cancel probe sees FILLED
                acct_cancel_frame = AccountSnapshot(
                    captured_at=t_cancel.isoformat(),
                    equity=Decimal("1000000"),
                    available=Decimal("850000"),
                    positions=[
                        Position(_CID, "SHORT", today_qty=3, yesterday_qty=0, total_qty=3, avg_price=Decimal("2657"))
                    ],
                    orders=[
                        Order(
                            order_id=oid,
                            contract=_CID,
                            side="SELL",
                            offset="OPEN",
                            quantity=7,
                            filled_quantity=3,
                            filled_quantity_known=True,
                            status=OrderStatus.PARTIAL,
                        )
                    ],
                    trades=[],
                    extra={
                        "positions_complete": True,
                        "orders_complete": True,
                        "trades_complete": False,
                        "captured_mono": 10.0,
                    },
                )
                with patch("time.time", return_value=t_cancel.timestamp()):
                    run_once(
                        state=st,
                        snapshot=_ao_quote(t_cancel),
                        account=acct_cancel_frame,
                        frame={"wall_time": t_cancel.isoformat()},
                        spec=spec,
                        settings=settings,
                        bridge=bridge,
                        contract_id=_CID,
                        session_window=_night_session(),
                        allow_convergence=True,
                        check_execution_allowed=lambda: (True, "OK"),
                    )
                # Assert immediately on the FILLED frame before subsequent frames can mask it
                self.assertIsNone(st["pending_order"])
                self.assertEqual(
                    st["position"]["target_max_qty"], 7, f"{label}: target_max_qty must reach 7 on FILLED frame"
                )
                open_fills_sum = sum(int(f["quantity"]) for f in st["fills"] if f.get("effect") == "OPEN")
                self.assertEqual(open_fills_sum, 7, f"{label}: applied OPEN fills must total 7")

                # Subsequent frames (+34s .. +40s) with complete 7-lot position & trades -> ZERO excess close orders
                for step_idx, sec in enumerate((34, 36, 38, 40), start=1):
                    dt = t0 + timedelta(seconds=sec)
                    acct_full = AccountSnapshot(
                        captured_at=dt.isoformat(),
                        equity=Decimal("1000000"),
                        available=Decimal("850000"),
                        positions=[
                            Position(
                                _CID, "SHORT", today_qty=7, yesterday_qty=0, total_qty=7, avg_price=Decimal("2657")
                            )
                        ],
                        orders=[
                            Order(
                                order_id=oid,
                                contract=_CID,
                                side="SELL",
                                offset="OPEN",
                                quantity=7,
                                filled_quantity=7,
                                filled_quantity_known=True,
                                status=OrderStatus.FILLED,
                            )
                        ],
                        trades=[
                            Trade("TRD-1", oid, _CID, "SELL", "OPEN", 3, Decimal("2657"), t0.isoformat()),
                            Trade("TRD-2", oid, _CID, "SELL", "OPEN", 4, Decimal("2657"), dt.isoformat()),
                        ],
                        extra={
                            "positions_complete": True,
                            "orders_complete": True,
                            "trades_complete": True,
                            "captured_mono": 10.0 + step_idx * 2.0,
                        },
                    )
                    with patch("time.time", return_value=dt.timestamp()):
                        run_once(
                            state=st,
                            snapshot=_ao_quote(dt),
                            account=acct_full,
                            frame={"wall_time": dt.isoformat()},
                            spec=spec,
                            settings=settings,
                            bridge=bridge,
                            contract_id=_CID,
                            session_window=_night_session(),
                            allow_convergence=True,
                            check_execution_allowed=lambda: (True, "OK"),
                        )
                self.assertEqual(bridge.submitted_intents, [], f"{label}: must NOT emit CONVERGE_EXCESS_POS close")
                self.assertEqual(st["position"]["target_max_qty"], 7)
                open_fills_after = sum(int(f["quantity"]) for f in st["fills"] if f.get("effect") == "OPEN")
                self.assertEqual(
                    open_fills_after, 7, f"{label}: real trades must replace synthetic fills keeping total=7"
                )

    # ------------------------------------------------------------------
    # E5: Regular 2411 reconcile sees FILLED with 7 / unknown / stale 3; plus CANCELED(3) control
    # ------------------------------------------------------------------
    def test_e5_regular_reconcile_filled_with_lagging_or_unknown_qty_and_canceled_control(self) -> None:
        t0 = datetime(2026, 12, 22, 23, 21, 3, tzinfo=_BJ)

        for label, reported_qty, filled_known in [
            ("exact_7", 7, True),
            ("unknown_blank", 0, False),
            ("stale_3", 3, True),
        ]:
            with self.subTest(case=label):
                oid = f"MOCK-E5-{label}"
                st = _partial_open_state(oid, submitted_at=t0.timestamp())
                bridge = MockBridge(auto_fill=True, equity=Decimal("1000000"), available=Decimal("850000"))
                bridge.connect()
                bridge.seed_position(_CID, "SHORT", today_qty=7, avg_price=Decimal("2657"))

                # +4s: 2412 frozen/unavailable, 2411 shows FILLED with lagging/unknown qty
                t1 = t0 + timedelta(seconds=4)
                acct_t1 = AccountSnapshot(
                    captured_at=t1.isoformat(),
                    equity=Decimal("1000000"),
                    available=Decimal("850000"),
                    positions=[
                        Position(_CID, "SHORT", today_qty=3, yesterday_qty=0, total_qty=3, avg_price=Decimal("2657"))
                    ],
                    orders=[
                        Order(
                            order_id=oid,
                            contract=_CID,
                            side="SELL",
                            offset="OPEN",
                            quantity=7,
                            filled_quantity=reported_qty,
                            filled_quantity_known=filled_known,
                            status=OrderStatus.FILLED,
                        )
                    ],
                    trades=None,
                    extra={
                        "positions_complete": True,
                        "orders_complete": True,
                        "trades_complete": False,
                        "captured_mono": 20.0,
                    },
                )
                reconcile_symbol_state(st, _CID, acct_t1, trading_day=_DAY, now_ts=t1.timestamp())
                self.assertIsNone(st["pending_order"])
                self.assertEqual(st["position"]["target_max_qty"], 7, f"{label}: must recognize full 7 lots on FILLED")
                self.assertEqual(sum(int(f["quantity"]) for f in st["fills"] if f.get("effect") == "OPEN"), 7)

                # +6s & +8s: all tables catch up to 7 lots -> zero extra close
                settings = default_trade_settings() | {"half_close_enabled": False}
                for step_idx, sec in enumerate((6, 8), start=1):
                    dt = t0 + timedelta(seconds=sec)
                    acct_full = AccountSnapshot(
                        captured_at=dt.isoformat(),
                        equity=Decimal("1000000"),
                        available=Decimal("850000"),
                        positions=[
                            Position(
                                _CID, "SHORT", today_qty=7, yesterday_qty=0, total_qty=7, avg_price=Decimal("2657")
                            )
                        ],
                        orders=[
                            Order(
                                order_id=oid,
                                contract=_CID,
                                side="SELL",
                                offset="OPEN",
                                quantity=7,
                                filled_quantity=7,
                                filled_quantity_known=True,
                                status=OrderStatus.FILLED,
                            )
                        ],
                        trades=[
                            Trade("TRD-E5-1", oid, _CID, "SELL", "OPEN", 3, Decimal("2657"), t0.isoformat()),
                            Trade("TRD-E5-2", oid, _CID, "SELL", "OPEN", 4, Decimal("2657"), dt.isoformat()),
                        ],
                        extra={
                            "positions_complete": True,
                            "orders_complete": True,
                            "trades_complete": True,
                            "captured_mono": 20.0 + step_idx * 2.0,
                        },
                    )
                    run_once(
                        state=st,
                        snapshot=_ao_quote(dt),
                        account=acct_full,
                        frame={"wall_time": dt.isoformat()},
                        spec=_ao_spec(),
                        settings=settings,
                        bridge=bridge,
                        contract_id=_CID,
                        session_window=_night_session(),
                        allow_convergence=True,
                        check_execution_allowed=lambda: (True, "OK"),
                    )
                self.assertEqual(bridge.submitted_intents, [])
                self.assertEqual(sum(int(f["quantity"]) for f in st["fills"] if f.get("effect") == "OPEN"), 7)

        # Counter-example: partial fill 3 then CANCELED (filled_quantity_known=True) MUST stay at 3, NOT 7
        st_can = _partial_open_state("MOCK-E5-CAN", submitted_at=t0.timestamp())
        acct_can = AccountSnapshot(
            captured_at=(t0 + timedelta(seconds=4)).isoformat(),
            positions=[Position(_CID, "SHORT", today_qty=3, yesterday_qty=0, total_qty=3, avg_price=Decimal("2657"))],
            orders=[
                Order(
                    order_id="MOCK-E5-CAN",
                    contract=_CID,
                    side="SELL",
                    offset="OPEN",
                    quantity=7,
                    filled_quantity=3,
                    filled_quantity_known=True,
                    status=OrderStatus.CANCELED,
                )
            ],
            trades=[],
            extra={"positions_complete": True, "orders_complete": True, "trades_complete": True, "captured_mono": 30.0},
        )
        reconcile_symbol_state(st_can, _CID, acct_can, trading_day=_DAY, now_ts=(t0 + timedelta(seconds=4)).timestamp())
        self.assertIsNone(st_can["pending_order"])
        self.assertEqual(st_can["position"]["target_max_qty"], 3)
        self.assertEqual(sum(int(f["quantity"]) for f in st_can["fills"] if f.get("effect") == "OPEN"), 3)

    # ------------------------------------------------------------------
    # E4: Prefix collision MOCK-PF-1 vs old REDUCE fill MOCK-PF-10
    # ------------------------------------------------------------------
    def test_e4_order_id_prefix_collision_with_old_reduce_fill_does_not_suppress_delta(self) -> None:
        t0 = datetime(2026, 12, 22, 23, 21, 3, tzinfo=_BJ)
        t_cancel = t0 + timedelta(seconds=32)

        st = _partial_open_state("MOCK-PF-1", submitted_at=t0.timestamp())
        # Insert an older REDUCE fill whose order_id has MOCK-PF-1 as a prefix ("MOCK-PF-10")
        st["fills"].insert(
            0,
            {
                "event_seq": 0,
                "contract_id": _CID,
                "direction": "SHORT",
                "trading_day": _DAY,
                "quantity": 4,
                "effect": "REDUCE",
                "trade_key": "ord-MOCK-PF-10",
                "managed": True,
                "order_id": "MOCK-PF-10",
                "offset_kind": "CLOSE",
            },
        )
        bridge = MockBridge(auto_fill=True, equity=Decimal("1000000"), available=Decimal("850000"))
        bridge.connect()
        bridge.cancel_order = lambda oid, **_kw: ExecutionResult(  # type: ignore[method-assign]
            ok=False,
            status=OrderStatus.FILLED,
            reason="ALREADY_FILLED",
            order_id=oid,
            contract=_CID,
            raw_details={"filled_quantity": 7, "definitely_not_sent": True, "send_possible": False},
        )
        acct = AccountSnapshot(
            captured_at=t_cancel.isoformat(),
            equity=Decimal("1000000"),
            available=Decimal("850000"),
            positions=[Position(_CID, "SHORT", today_qty=7, yesterday_qty=0, total_qty=7, avg_price=Decimal("2657"))],
            orders=[
                Order(
                    order_id="MOCK-PF-1",
                    contract=_CID,
                    side="SELL",
                    offset="OPEN",
                    quantity=7,
                    filled_quantity=3,
                    filled_quantity_known=True,
                    status=OrderStatus.PARTIAL,
                )
            ],
            trades=[],
            extra={
                "positions_complete": True,
                "orders_complete": True,
                "trades_complete": False,
                "captured_mono": 40.0,
            },
        )
        with patch("time.time", return_value=t_cancel.timestamp()):
            run_once(
                state=st,
                snapshot=_ao_quote(t_cancel),
                account=acct,
                frame={"wall_time": t_cancel.isoformat()},
                spec=_ao_spec(),
                settings=default_trade_settings() | {"pending_cancel_seconds": 30},
                bridge=bridge,
                contract_id=_CID,
                session_window=_night_session(),
                allow_convergence=True,
                check_execution_allowed=lambda: (True, "OK"),
            )
        open_pf1_total = sum(
            int(f["quantity"])
            for f in st["fills"]
            if f.get("effect") == "OPEN" and str(f.get("order_id") or "") == "MOCK-PF-1"
        )
        reduce_pf10_total = sum(
            int(f["quantity"])
            for f in st["fills"]
            if f.get("effect") == "REDUCE" and str(f.get("order_id") or "") == "MOCK-PF-10"
        )
        self.assertEqual(open_pf1_total, 7, "MOCK-PF-1 must record +4 delta (total 7), unaffected by MOCK-PF-10")
        self.assertEqual(reduce_pf10_total, 4, "Historical MOCK-PF-10 REDUCE fill must remain untouched")

    # ------------------------------------------------------------------
    # E2 (stop-loss control) & E3 (half-close stage 1 under 2410 lag 0/1/2)
    # ------------------------------------------------------------------
    def _run_lagged_exit_scenario(
        self, *, lag_frames: int, half_close: bool, quote_last: str
    ) -> tuple[int, int, int | None]:
        t0 = datetime(2026, 12, 22, 23, 25, 0, tzinfo=_BJ)
        st = default_symbol_state()
        st["trading_day"] = _DAY
        st["position_cycle_id"] = "cyc-lag-1"
        st["position"] = {
            "direction": "SHORT",
            "actual_qty": 3 if lag_frames > 0 else 7,
            "target_max_qty": 7,
            "theory": "2657",
            "stop": "8",
            "profit": "20",
            "peak": "0",
            "protected": False,
            "half_stage": 0,
            "exit_target": None,
            "open_aligned_in_2410": lag_frames == 0,
            "open_expected_qty": 7,
            "open_filled_at": t0.timestamp(),
        }
        bridge = MockBridge(auto_fill=True, equity=Decimal("1000000"), available=Decimal("850000"))
        bridge.connect()
        bridge.seed_position(_CID, "SHORT", today_qty=7, avg_price=Decimal("2657"))

        settings = default_trade_settings() | {
            "half_close_enabled": half_close,
            "half_stage2": False,
            "exit_retry_cooldown_seconds": 0,
        }
        spec = _ao_spec()
        first_target: int | None = None

        for frame_idx in range(6):
            dt = t0 + timedelta(seconds=frame_idx * 2)
            real_pos_qty = sum(p.total_qty for p in bridge.get_positions() if p.contract == _CID)
            # During lag_frames, 2410 shows at most 3 lots (minus any already closed from visible 3)
            closed_so_far = 7 - real_pos_qty
            visible_qty = max(0, 3 - closed_so_far) if frame_idx < lag_frames else real_pos_qty
            pos_list = (
                [
                    Position(
                        _CID,
                        "SHORT",
                        today_qty=visible_qty,
                        yesterday_qty=0,
                        total_qty=visible_qty,
                        available_qty=visible_qty,
                        avg_price=Decimal("2657"),
                    )
                ]
                if visible_qty > 0
                else []
            )
            acct = AccountSnapshot(
                captured_at=dt.isoformat(),
                equity=Decimal("1000000"),
                available=Decimal("850000"),
                positions=pos_list,
                orders=bridge.get_orders(),
                trades=bridge.get_trades(),
                extra={
                    "positions_complete": True,
                    "orders_complete": True,
                    "trades_complete": True,
                    "captured_mono": 100.0 + frame_idx * 2.0,
                },
            )
            with patch("time.time", return_value=dt.timestamp()):
                run_once(
                    state=st,
                    snapshot=_ao_quote(dt, last=quote_last, high="2677", low="2645"),
                    account=acct,
                    frame={"wall_time": dt.isoformat()},
                    spec=spec,
                    settings=settings,
                    bridge=bridge,
                    contract_id=_CID,
                    session_window=_night_session(),
                    allow_convergence=True,
                    check_execution_allowed=lambda: (True, "OK"),
                )
            if frame_idx == 0 and st.get("position") is not None:
                first_target = st["position"].get("exit_target")

        final_rem = sum(p.total_qty for p in bridge.get_positions() if p.contract == _CID)
        total_closed = sum(i.quantity for i in bridge.submitted_intents)
        return final_rem, total_closed, first_target

    def test_e2_stop_loss_closes_all_7_under_2410_lag_0_1_2(self) -> None:
        for lag in (0, 1, 2):
            with self.subTest(lag=lag):
                rem, closed, _ = self._run_lagged_exit_scenario(lag_frames=lag, half_close=False, quote_last="2665")
                self.assertEqual(rem, 0, f"lag={lag}: stop loss must flatten all 7 lots")
                self.assertEqual(closed, 7, f"lag={lag}: total closed must be exactly 7")

    def test_e3_half_close_stage1_keeps_3_lots_under_2410_lag_0_1_2(self) -> None:
        for lag in (0, 1, 2):
            with self.subTest(lag=lag):
                rem, closed, first_target = self._run_lagged_exit_scenario(
                    lag_frames=lag, half_close=True, quote_last="2647"
                )
                self.assertEqual(first_target, 3, f"lag={lag}: stage-1 half_close_target(7) must be 3, not 1")
                self.assertEqual(closed, 4, f"lag={lag}: total closed must be 4")
                self.assertEqual(rem, 3, f"lag={lag}: remaining position must be 3")

    def test_resolve_order_fill_quantity_pure_contract_boundaries(self) -> None:
        from strategy_core.state.reconcile import FillQuantityFact, QuantityOutcome, resolve_order_fill_quantity

        # Unreadable applied ledger -> NEEDS_RECHECK (must not raise TypeError)
        r_none = resolve_order_fill_quantity(
            FillQuantityFact(OrderStatus.FILLED, original=7, previous=3, reported=3, trades=None, applied=None)
        )
        self.assertEqual(r_none.outcome, QuantityOutcome.NEEDS_RECHECK)

        # FILLED with stale reported=3 -> OK, cumulative=7, delta=4, source_discrepancy=True
        r_filled = resolve_order_fill_quantity(
            FillQuantityFact(OrderStatus.FILLED, original=7, previous=3, reported=3, trades=None, applied=3)
        )
        self.assertEqual(r_filled.outcome, QuantityOutcome.OK)
        self.assertEqual(r_filled.cumulative, 7)
        self.assertEqual(r_filled.delta, 4)
        self.assertTrue(r_filled.source_discrepancy)

        # CANCELED with unreadable reported=None -> LOWER_BOUND_RECHECK (known 3 is only a lower bound)
        r_lb = resolve_order_fill_quantity(
            FillQuantityFact(OrderStatus.CANCELED, original=7, previous=3, reported=None, trades=None, applied=3)
        )
        self.assertEqual(r_lb.outcome, QuantityOutcome.LOWER_BOUND_RECHECK)
        self.assertEqual(r_lb.cumulative, 3)
        self.assertEqual(r_lb.delta, 0)

        # Any value exceeding original -> CONFLICT (no silent truncation)
        r_conf = resolve_order_fill_quantity(
            FillQuantityFact(OrderStatus.PARTIAL, original=7, previous=3, reported=8, trades=None, applied=3)
        )
        self.assertEqual(r_conf.outcome, QuantityOutcome.CONFLICT)


if __name__ == "__main__":
    unittest.main()
