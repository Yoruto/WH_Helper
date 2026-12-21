"""Targeted regression tests for Step 1 P0/P1 account-fact safety fixes."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from bridges.mock import MockBridge
from bridges.wh6 import WH6Bridge
from contracts import AccountSnapshot, ExecutionResult, MarketQuote, Order, OrderStatus, Position
from strategy_core.execution.order_risk import locally_ttl_expired
from strategy_core.runtime.order_dispatch import _plan_close_offsets
from strategy_core.runtime.runner import MultiSymbolRunner, run_once
from strategy_core.scheduling.sessions import SessionWindow
from strategy_core.state import apply_order_fill_to_state, default_symbol_state, reconcile_symbol_state
from strategy_core.state.reconcile import UNCONFIRMED_PENDING_TTL_SECONDS

_BEIJING = timezone(timedelta(hours=8))


def _acct(
    *,
    positions: list[Position] | None = None,
    orders: list[Order] | None = None,
    extra: dict | None = None,
) -> AccountSnapshot:
    return AccountSnapshot(
        captured_at="2026-12-21T14:30:00+08:00",
        equity=Decimal("1000000"),
        available=Decimal("900000"),
        risk_ratio=Decimal("0.10"),
        positions=positions if positions is not None else [],
        orders=orders if orders is not None else [],
        trades=[],
        extra=extra or {},
    )


def _session(day: str = "2026-12-21") -> SessionWindow:
    return SessionWindow(
        trading_day=day,
        session_open=f"{day}T09:00:00+08:00",
        session_close=f"{day}T15:00:00+08:00",
        is_opening_session=True,
        force_close_at_end=True,
        from_calendar=True,
        is_break=False,
        calendar_status="COMPLETE",
        trading_day_confirmed=True,
    )


@dataclass(frozen=True)
class _SimpleQuote:
    contract_id: str
    source_time_utc: str | None
    last: str | None
    day_high: str | None
    day_low: str | None
    bid1: str | None
    ask1: str | None
    tick_size: str | None
    lower_limit: str | None
    upper_limit: str | None


def _quote(contract_id: str, price: float, wall_iso: str, tick_size: str = "0.1") -> MarketQuote:
    return _SimpleQuote(
        contract_id=contract_id,
        source_time_utc=wall_iso,
        last=str(price),
        bid1=str(price),
        ask1=str(price),
        day_high=str(price + 1),
        day_low=str(price - 1),
        tick_size=tick_size,
        lower_limit=str(price - 50),
        upper_limit=str(price + 50),
    )


class P0FactSyncFixesTests(unittest.TestCase):
    def test_reduce_fill_opposite_direction_does_not_mutate_strategy_position(self) -> None:
        st = default_symbol_state()
        st["position"] = {
            "direction": "LONG",
            "owned": 2,
            "theory": "500.0",
            "stop": "2.0",
            "profit": "3.0",
            "peak": "0",
            "protected": False,
            "half_stage": 0,
            "exit_target": None,
            "entry_kind": "NORMAL_ENTRY",
        }
        # BUY CLOSE closes a SHORT position, NOT our LONG 2 strategy position.
        apply_order_fill_to_state(
            st,
            contract_id="INE.sc2702",
            side="BUY",
            offset="CLOSE",
            filled_qty=1,
            trading_day="2026-12-21",
            trade_key="trd-close-short-1",
            update_position=True,
        )
        self.assertIsNotNone(st["position"])
        self.assertEqual(st["position"]["direction"], "LONG")
        self.assertEqual(st["position"]["actual_qty"], 2)

        # SELL CLOSE closes our LONG position -> decrements from 2 to 1.
        apply_order_fill_to_state(
            st,
            contract_id="INE.sc2702",
            side="SELL",
            offset="CLOSE",
            filled_qty=1,
            trading_day="2026-12-21",
            trade_key="trd-close-long-1",
            update_position=True,
        )
        self.assertEqual(st["position"]["actual_qty"], 1)

    def test_cancel_outcome_reduce_opposite_direction_does_not_mutate_position(self) -> None:
        st = default_symbol_state()
        st["position"] = {
            "direction": "LONG",
            "owned": 2,
            "theory": "500.0",
            "stop": "2.0",
            "profit": "3.0",
            "peak": "0",
            "protected": False,
            "half_stage": 0,
            "exit_target": None,
            "entry_kind": "NORMAL_ENTRY",
        }
        st["pending_order"] = {
            "child_order_id": "cid-opp-close",
            "client_order_id": "cid-opp-close",
            "order_id": "ORD-OPP-1",
            "native_id": "ORD-OPP-1",
            "contract_id": "INE.sc2702",
            "effect": "REDUCE",
            "direction": "SHORT",  # closing opposite SHORT leg
            "native_offset": "CLOSE",
            "original_qty": 1,
            "filled_qty": 0,
            "reported_fill_qty": 0,
            "send_state": "NATIVE_SEEN",
            "broker_state": "ALIVE",
            "terminal_confirmed": False,
            "submitted_at": 1.0,
            "status": "SUBMITTED",
            "trading_day": "2026-12-21",
        }
        acct = _acct(
            positions=[
                Position(contract="INE.sc2702", direction="LONG", today_qty=2, yesterday_qty=0, total_qty=2),
                Position(contract="INE.sc2702", direction="SHORT", today_qty=1, yesterday_qty=0, total_qty=1),
            ],
            orders=[
                Order(
                    order_id="ORD-OPP-1",
                    contract="INE.sc2702",
                    side="BUY",
                    offset="CLOSE",
                    quantity=1,
                    filled_quantity=0,
                    status=OrderStatus.SUBMITTED,
                )
            ],
        )

        class _FillOnCancelBridge(MockBridge):
            def cancel_order(self, order_id: str, **kwargs) -> ExecutionResult:
                return ExecutionResult(
                    ok=True,
                    status=OrderStatus.FILLED,
                    reason="filled",
                    order_id=order_id,
                    contract="INE.sc2702",
                    raw_details={"filled_quantity": 1},
                )

        bridge = _FillOnCancelBridge(auto_fill=True)
        bridge.connect()
        wall_iso = "2026-12-21T14:30:00+08:00"
        spec = {
            "contract_id": "INE.sc2702",
            "open_offset": "4.0",
            "stop_offset": "0.5",
            "profit_offset": "0.6",
            "tick_size": "0.1",
            "multiplier": "1000",
            "order_volume": 1,
        }
        out, res = run_once(
            state=st,
            snapshot=_quote("INE.sc2702", 500.0, wall_iso),
            account=acct,
            frame={"wall_time": wall_iso},
            spec=spec,
            settings={"pending_cancel_seconds": 1.0, "block_trading_breaks": False},
            bridge=bridge,
            session_window=_session(),
            contract_id="INE.sc2702",
        )
        self.assertEqual(out["decision"]["reason"], "PENDING_TIMEOUT_CANCEL")
        self.assertIsNotNone(res)
        self.assertIsNone(st["pending_order"])
        # LONG 2 must be completely untouched.
        self.assertIsNotNone(st["position"])
        self.assertEqual(st["position"]["direction"], "LONG")
        self.assertEqual(st["position"]["actual_qty"], 2)

    def test_incomplete_or_stale_snapshot_blocks_ttl_expiry_and_drift_clear(self) -> None:
        t0 = 1_797_823_825.0
        for bad_extra in (
            {"orders_complete": False, "positions_complete": True, "stale": False},
            {"orders_complete": True, "positions_complete": False, "stale": False},
            {"orders_complete": True, "positions_complete": True, "stale": True},
        ):
            with self.subTest(bad_extra=bad_extra):
                st = default_symbol_state()
                st["position"] = {
                    "direction": "LONG",
                    "owned": 1,
                    "theory": "500.0",
                    "stop": "2.0",
                    "profit": "3.0",
                    "peak": "0",
                    "protected": False,
                    "half_stage": 0,
                    "exit_target": None,
                    "entry_kind": "NORMAL_ENTRY",
                }
                st["pending_order"] = {
                    "client_order_id": "cli-unk-1",
                    "order_id": None,
                    "contract_id": "SHFE.au2702",
                    "effect": "OPEN",
                    "direction": "LONG",
                    "native_offset": "OPEN",
                    "original_qty": 1,
                    "send_state": "UNKNOWN",
                    "broker_state": "NOT_SEEN",
                    "status": "UNKNOWN",
                    "submitted_at": t0,
                    "trading_day": "2026-12-21",
                }
                acct = _acct(positions=[], orders=[], extra=bad_extra)
                warns = reconcile_symbol_state(
                    st,
                    "SHFE.au2702",
                    acct,
                    trading_day="2026-12-21",
                    now_ts=t0 + UNCONFIRMED_PENDING_TTL_SECONDS + 30.0,
                )
                self.assertIsNotNone(st["pending_order"])
                self.assertFalse(any(w.startswith("PENDING_TTL_EXPIRED:") for w in warns))
                if bad_extra["positions_complete"] is False or bad_extra["stale"] is True:
                    self.assertIsNotNone(st["position"])
                    self.assertIn("POSITIONS_UNAVAILABLE", warns)

    def test_bridge_completeness_defaults(self) -> None:
        # MockBridge populates explicit complete & fresh metadata.
        mock = MockBridge()
        mock.connect()
        m_snap = mock.get_account()
        self.assertIs(m_snap.extra.get("positions_complete"), True)
        self.assertIs(m_snap.extra.get("orders_complete"), True)
        self.assertIs(m_snap.extra.get("trades_complete"), True)
        self.assertIs(m_snap.extra.get("stale"), False)

        # WH6Bridge defaults missing *_complete attributes on raw snapshot to False (never True).
        wh6 = WH6Bridge()
        raw_missing_flags = SimpleNamespace(
            captured_at="2026-12-21T14:30:00+08:00",
            process=SimpleNamespace(pid=1234, wh6_version="6.8.964", masked_account="131*****959"),
            funds={"equity": "100000", "available": "90000", "risk_ratio": "0.1"},
            account_hwnd=100,
            account_window_minimized=False,
            current_contract=None,
            positions=[],
            orders=[],
            trades=[],
        )
        with patch.object(wh6, "_read_raw_account", return_value=raw_missing_flags):
            w_snap = wh6.get_account()
        self.assertIs(w_snap.extra.get("positions_complete"), False)
        self.assertIs(w_snap.extra.get("orders_complete"), False)
        self.assertIs(w_snap.extra.get("trades_complete"), False)

    def test_locally_ttl_expired_accepts_bool_true_and_dict(self) -> None:
        base = {"native_id": None, "broker_state": "NOT_SEEN", "filled_qty": 0}
        self.assertTrue(locally_ttl_expired({**base, "local_ttl_expiry": True}))
        self.assertTrue(locally_ttl_expired({**base, "local_ttl_expiry": {"expired_at": 1.0}}))
        self.assertFalse(locally_ttl_expired({**base, "local_ttl_expiry": {"superseded_by_native": True}}))
        self.assertFalse(locally_ttl_expired({**base, "local_ttl_expiry": False}))

    def test_plan_close_offsets_deducts_active_close_orders(self) -> None:
        st = default_symbol_state()
        pos = Position(contract="SHFE.rb2701", direction="LONG", today_qty=2, yesterday_qty=1, total_qty=3)

        # Already working CLOSE_TODAY 1 + CLOSE 1 => only 1 today lot left to close.
        orders_partial = [
            Order(
                order_id="O1",
                contract="SHFE.rb2701",
                side="SELL",
                offset="CLOSE_TODAY",
                quantity=1,
                filled_quantity=0,
                status=OrderStatus.SUBMITTED,
            ),
            Order(
                order_id="O2",
                contract="SHFE.rb2701",
                side="SELL",
                offset="CLOSE",
                quantity=1,
                filled_quantity=0,
                status=OrderStatus.SUBMITTED,
            ),
        ]
        routes = _plan_close_offsets(
            state=st,
            contract_id="SHFE.rb2701",
            direction="LONG",
            trading_day="2026-12-21",
            account=_acct(positions=[pos], orders=orders_partial),
            close_lots=3,
        )
        self.assertEqual(routes, [("CLOSE_TODAY", 1)])

        # Fully reserved => return [] (no duplicate close order).
        orders_full = [
            Order(
                order_id="O3",
                contract="SHFE.rb2701",
                side="SELL",
                offset="CLOSE_TODAY",
                quantity=2,
                filled_quantity=0,
                status=OrderStatus.SUBMITTED,
            ),
            Order(
                order_id="O4",
                contract="SHFE.rb2701",
                side="SELL",
                offset="CLOSE",
                quantity=1,
                filled_quantity=0,
                status=OrderStatus.SUBMITTED,
            ),
        ]
        routes_full = _plan_close_offsets(
            state=st,
            contract_id="SHFE.rb2701",
            direction="LONG",
            trading_day="2026-12-21",
            account=_acct(positions=[pos], orders=orders_full),
            close_lots=3,
        )
        self.assertEqual(routes_full, [])

    def test_converge_excess_pos_deducts_active_close_and_respects_orders_complete(self) -> None:
        spec = {
            "contract_id": "INE.sc2702",
            "open_offset": "4.0",
            "stop_offset": "0.5",
            "profit_offset": "0.6",
            "tick_size": "0.1",
            "multiplier": "1000",
            "order_volume": 1,
        }
        wall_iso = "2026-12-21T14:30:00+08:00"
        excess_pos = Position(contract="INE.sc2702", direction="LONG", today_qty=2, yesterday_qty=0, total_qty=2)

        # Case A: 1 lot already reserved by active close -> only converge remaining 1 lot
        acct_reserved_1 = _acct(
            positions=[excess_pos],
            orders=[
                Order(
                    order_id="O-CL-1",
                    contract="INE.sc2702",
                    side="SELL",
                    offset="CLOSE",
                    quantity=1,
                    filled_quantity=0,
                    status=OrderStatus.SUBMITTED,
                )
            ],
            extra={"positions_complete": True, "orders_complete": True, "stale": False},
        )
        b1 = MockBridge(auto_fill=True)
        b1.connect()
        b1.seed_position("INE.sc2702", "LONG", today_qty=2)
        out1, res1 = run_once(
            state=default_symbol_state(),
            snapshot=_quote("INE.sc2702", 576.9, wall_iso),
            account=acct_reserved_1,
            frame={"wall_time": wall_iso},
            spec=spec,
            settings={"block_trading_breaks": False},
            bridge=b1,
            session_window=_session(),
            contract_id="INE.sc2702",
            allow_convergence=True,
            check_execution_allowed=lambda: (True, "OK"),
        )
        self.assertEqual(out1["decision"]["reason"], "CONVERGE_EXCESS_POS")
        self.assertEqual(out1["decision"]["lots"], 1)
        self.assertIsNotNone(res1)

        # Case B: orders_complete=False -> do NOT converge
        acct_incomplete = _acct(
            positions=[excess_pos],
            orders=[],
            extra={"positions_complete": True, "orders_complete": False, "stale": False},
        )
        b2 = MockBridge(auto_fill=True)
        b2.connect()
        b2.seed_position("INE.sc2702", "LONG", today_qty=2)
        out2, res2 = run_once(
            state=default_symbol_state(),
            snapshot=_quote("INE.sc2702", 576.9, wall_iso),
            account=acct_incomplete,
            frame={"wall_time": wall_iso},
            spec=spec,
            settings={"block_trading_breaks": False},
            bridge=b2,
            session_window=_session(),
            contract_id="INE.sc2702",
            allow_convergence=True,
            check_execution_allowed=lambda: (True, "OK"),
        )
        self.assertIsNone(res2)
        self.assertNotEqual(out2["decision"].get("reason"), "CONVERGE_EXCESS_POS")

    def test_tail_close_without_tick_runs_before_snapped_contracts(self) -> None:
        wall_dt = datetime(2026, 12, 21, 14, 59, 0, tzinfo=_BEIJING)

        class _SingleTickFeed:
            def __init__(self, quotes: list[MarketQuote]) -> None:
                self._quotes = list(quotes)

            def poll_supervision(self) -> None:
                return None

            def drain_snapshots(self) -> list[MarketQuote]:
                q, self._quotes = self._quotes, []
                return q

        spec_close = {
            "contract_id": "SHFE.al2702",
            "open_offset": "60",
            "stop_offset": "20",
            "profit_offset": "25",
            "tick_size": "5",
            "multiplier": "5",
            "order_volume": 1,
        }
        spec_flat = {
            "contract_id": "SHFE.rb2701",
            "open_offset": "20",
            "stop_offset": "10",
            "profit_offset": "15",
            "tick_size": "1",
            "multiplier": "10",
            "order_volume": 1,
        }
        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        bridge.seed_position("SHFE.al2702", "LONG", today_qty=1)

        with tempfile.TemporaryDirectory() as tmp:
            runner = MultiSymbolRunner(
                symbols=[spec_close, spec_flat],
                settings={"close_before_seconds": 90},
                bridge=bridge,
                market_feed=_SingleTickFeed([_quote("SHFE.rb2701", 3500.0, wall_dt.isoformat(), tick_size="1")]),
                state_path=Path(tmp) / "state.json",
            )
            runner.state_by_symbol["SHFE.al2702"]["position"] = {
                "direction": "LONG",
                "owned": 1,
                "theory": "19160.0",
                "stop": "200.0",
                "profit": "200.0",
                "peak": "0",
                "protected": False,
                "half_stage": 0,
                "exit_target": None,
                "entry_kind": "NORMAL_ENTRY",
            }
            events = runner.step(now=wall_dt)
            self.assertEqual(len(events), 2)
            self.assertEqual(events[0]["contract_id"], "SHFE.al2702")
            self.assertEqual(events[0]["outcome"]["decision"]["reason"], "SCHEDULED_CLOSE")
            self.assertEqual(events[1]["contract_id"], "SHFE.rb2701")


if __name__ == "__main__":
    unittest.main()
