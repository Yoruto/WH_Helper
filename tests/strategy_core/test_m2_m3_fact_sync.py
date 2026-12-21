"""Regression tests for M2 (independent active orders & partial-fill protection) and M3 (trade sync & target_max_qty)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from bridges.mock import MockBridge
from contracts import AccountSnapshot, MarketQuote, Order, OrderStatus, Position, Trade
from strategy_core.dsv.transition import protect
from strategy_core.runtime.runner import MultiSymbolRunner, run_once
from strategy_core.scheduling.sessions import SessionWindow
from strategy_core.state import StateStore, apply_order_fill_to_state, default_symbol_state, reconcile_symbol_state
from strategy_core.state.reconcile import sync_account_trades
from workbench.view_state import derive_symbol_row_update

_BEIJING = timezone(timedelta(hours=8))


def _acct(
    *,
    positions: list[Position] | None = None,
    orders: list[Order] | None = None,
    trades: list[Trade] | None = None,
    extra: dict | None = None,
) -> AccountSnapshot:
    base_extra = {
        "source": "test",
        "account_id": "SIM-001",
        "stale": False,
        "positions_complete": positions is not None,
        "orders_complete": orders is not None,
        "trades_complete": trades is not None,
    }
    if extra:
        base_extra.update(extra)
    return AccountSnapshot(
        captured_at="2026-12-21T14:30:00+08:00",
        equity=Decimal("1000000"),
        available=Decimal("900000"),
        risk_ratio=Decimal("0.10"),
        positions=positions,
        orders=orders,
        trades=trades,
        extra=base_extra,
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


def _quote(contract_id: str, price: float, wall_iso: str, tick_size: str = "1") -> MarketQuote:
    return _SimpleQuote(
        contract_id=contract_id,
        source_time_utc=wall_iso,
        last=str(price),
        bid1=str(price),
        ask1=str(price),
        day_high=str(price + 5),
        day_low=str(price - 5),
        tick_size=tick_size,
        lower_limit=str(price - 200),
        upper_limit=str(price + 200),
    )


class M2M3FactSyncTests(unittest.TestCase):
    def test_m2_unmatched_active_open_auto_cancels_when_running_and_respects_stop(self) -> None:
        spec = {
            "contract_id": "SHFE.rb2701",
            "open_offset": "20",
            "stop_offset": "10",
            "profit_offset": "15",
            "tick_size": "1",
            "multiplier": "10",
            "order_volume": 1,
        }
        wall_iso = "2026-12-21T14:30:00+08:00"
        unmatched_open = Order(
            order_id="ORD-ORPHAN-1",
            contract="SHFE.rb2701",
            side="BUY",
            offset="OPEN",
            quantity=1,
            filled_quantity=0,
            price=Decimal("3500"),
            status=OrderStatus.SUBMITTED,
        )
        acct = _acct(positions=[], orders=[unmatched_open], trades=[])

        canceled: list[str] = []

        class _CancelTrackBridge(MockBridge):
            def cancel_order(self, order_id: str, **kwargs):
                canceled.append(order_id)
                return super().cancel_order(order_id)

        # Stopped -> MUST NOT cancel
        b_stop = _CancelTrackBridge(auto_fill=False)
        b_stop.connect()
        b_stop._orders["ORD-ORPHAN-1"] = unmatched_open
        out_stop, res_stop = run_once(
            state=default_symbol_state(),
            snapshot=_quote("SHFE.rb2701", 3500.0, wall_iso),
            account=acct,
            frame={"wall_time": wall_iso},
            spec=spec,
            settings={"block_trading_breaks": False},
            bridge=b_stop,
            session_window=_session(),
            contract_id="SHFE.rb2701",
            check_execution_allowed=lambda: (False, "USER_STOPPED"),
        )
        self.assertIsNone(res_stop)
        self.assertEqual(canceled, [])
        self.assertTrue(out_stop["decision"]["reason"].startswith("EXECUTION_STOPPED:"))

        # Running -> auto-cancels unmatched active OPEN order
        b_run = _CancelTrackBridge(auto_fill=False)
        b_run.connect()
        b_run._orders["ORD-ORPHAN-1"] = unmatched_open
        out_run, res_run = run_once(
            state=default_symbol_state(),
            snapshot=_quote("SHFE.rb2701", 3500.0, wall_iso),
            account=acct,
            frame={"wall_time": wall_iso},
            spec=spec,
            settings={"block_trading_breaks": False},
            bridge=b_run,
            session_window=_session(),
            contract_id="SHFE.rb2701",
            check_execution_allowed=lambda: (True, "OK"),
        )
        self.assertEqual(out_run["decision"]["reason"], "UNMATCHED_OPEN_CANCEL")
        self.assertEqual(canceled, ["ORD-ORPHAN-1"])
        self.assertIsNotNone(res_run)

    def test_m2_unmatched_active_open_counts_in_occupancy_margin_and_symbols(self) -> None:
        orphan = Order(
            order_id="ORD-EXT-9",
            contract="SHFE.rb2701",
            side="BUY",
            offset="OPEN",
            quantity=2,
            filled_quantity=1,
            price=Decimal("4000"),
            status=OrderStatus.PARTIAL,
        )
        acct = _acct(positions=[], orders=[orphan], trades=[])
        margin, extra_syms, indet = MultiSymbolRunner._compute_unconfirmed_open_occupancy(
            {"SHFE.rb2701": default_symbol_state()},
            acct,
            {"SHFE.rb2701": {"multiplier": 10, "margin_per_lot": 5000}},
        )
        self.assertFalse(indet)
        self.assertEqual(extra_syms, 1)
        # Only remaining qty (2 - 1 = 1 lot) should be reserved
        self.assertEqual(margin, Decimal("5000"))

    def test_m2_partial_fill_open_stop_loss_cancels_remaining_open_immediately(self) -> None:
        spec = {
            "contract_id": "SHFE.rb2701",
            "open_offset": "20",
            "stop_offset": "10",
            "profit_offset": "20",
            "tick_size": "1",
            "multiplier": "10",
            "order_volume": 2,
        }
        wall_iso = "2026-12-21T14:30:00+08:00"
        st = default_symbol_state()
        st["position"] = {
            "direction": "LONG",
            "target_max_qty": 1,
            "actual_qty": 1,
            "theory": "3500",
            "stop": "10",
            "profit": "20",
            "peak": "0",
            "protected": False,
            "half_stage": 0,
            "exit_target": None,
            "entry_kind": "NORMAL_ENTRY",
        }
        st["pending_order"] = {
            "child_order_id": "cli-part-1",
            "client_order_id": "cli-part-1",
            "order_id": "ORD-PART-1",
            "native_id": "ORD-PART-1",
            "contract_id": "SHFE.rb2701",
            "effect": "OPEN",
            "direction": "LONG",
            "native_offset": "OPEN",
            "original_qty": 2,
            "filled_qty": 1,
            "reported_fill_qty": 1,
            "send_state": "NATIVE_SEEN",
            "broker_state": "ALIVE",
            "terminal_confirmed": False,
            "submitted_at": 1_797_834_600.0,  # brand new order, well below 60s TTL
            "status": "PARTIAL",
            "trading_day": "2026-12-21",
        }
        bridge = MockBridge(auto_fill=False)
        bridge.connect()
        bridge.seed_position("SHFE.rb2701", "LONG", today_qty=1)
        bridge._orders["ORD-PART-1"] = Order(
            order_id="ORD-PART-1",
            contract="SHFE.rb2701",
            side="BUY",
            offset="OPEN",
            quantity=2,
            filled_quantity=1,
            price=Decimal("3500"),
            status=OrderStatus.PARTIAL,
        )
        # Price drops to 3485 -> breaches stop (3500 - 10 = 3490)
        out1, res1 = run_once(
            state=st,
            snapshot=_quote("SHFE.rb2701", 3485.0, wall_iso),
            account=bridge.get_account(),
            frame={"wall_time": wall_iso},
            spec=spec,
            settings={"pending_cancel_seconds": 60.0, "block_trading_breaks": False, "protect_80_enabled": False},
            bridge=bridge,
            session_window=_session(),
            contract_id="SHFE.rb2701",
            check_execution_allowed=lambda: (True, "OK"),
        )
        self.assertEqual(out1["decision"]["reason"], "PENDING_EXIT_CANCEL_OPEN")
        self.assertEqual(out1["decision"]["exit_trigger"], "STOP_LOSS")
        self.assertIsNotNone(res1)
        self.assertEqual(res1.status, OrderStatus.CANCELED)
        self.assertIsNone(st["pending_order"])
        self.assertEqual(st["position"]["exit_target"], 0)

        # Next step immediately dispatches EXIT_RETRY to close the 1 filled lot
        out2, res2 = run_once(
            state=st,
            snapshot=_quote("SHFE.rb2701", 3485.0, wall_iso),
            account=bridge.get_account(),
            frame={"wall_time": wall_iso},
            spec=spec,
            settings={"pending_cancel_seconds": 60.0, "block_trading_breaks": False, "protect_80_enabled": False},
            bridge=bridge,
            session_window=_session(),
            contract_id="SHFE.rb2701",
            check_execution_allowed=lambda: (True, "OK"),
        )
        self.assertEqual(out2["decision"]["reason"], "EXIT_RETRY")
        self.assertIsNotNone(res2)

    def test_m3_trade_sync_stable_ids_and_anti_double_counting(self) -> None:
        st = default_symbol_state()
        # Fallback row-index trade_id must be ignored; real trade_id synced even when positions is None.
        trades = [
            Trade(
                trade_id="wh6-trd-1",
                order_id="O-FALLBACK",
                contract="SHFE.rb2701",
                side="BUY",
                offset="OPEN",
                quantity=1,
                price=Decimal("3500"),
            ),
            Trade(
                trade_id="T-REAL-1",
                order_id="O-EXT-1",
                contract="SHFE.rb2701",
                side="SELL",
                offset="CLOSE",
                quantity=1,
                price=Decimal("3510"),
            ),
        ]
        acct_no_pos = _acct(positions=None, orders=[], trades=trades)
        warns = reconcile_symbol_state(st, "SHFE.rb2701", acct_no_pos, trading_day="2026-12-21")
        self.assertIn("POSITIONS_UNAVAILABLE", warns)
        self.assertTrue(any(w.startswith("TRADE_SYNCED:T-REAL-1:") for w in warns))
        self.assertEqual(len(st["fills"]), 1)
        self.assertEqual(st["fills"][0]["order_id"], "O-EXT-1")
        self.assertFalse(st["fills"][0]["managed"])

        # Reading same trade again is a no-op
        warns2 = sync_account_trades(st, "SHFE.rb2701", acct_no_pos, trading_day="2026-12-21")
        self.assertEqual(warns2, [])
        self.assertEqual(len(st["fills"]), 1)

        # Synthetic-first then real trade for same order_id => NO duplicate lot in fills
        apply_order_fill_to_state(
            st,
            contract_id="SHFE.rb2701",
            side="BUY",
            offset="OPEN",
            filled_qty=2,
            trading_day="2026-12-21",
            trade_key="ord-O-SYN-1",
            order_id="O-SYN-1",
            update_position=False,
        )
        acct_dup = _acct(
            positions=[],
            orders=[],
            trades=[
                Trade(
                    trade_id="T-SYN-A",
                    order_id="O-SYN-1",
                    contract="SHFE.rb2701",
                    side="BUY",
                    offset="OPEN",
                    quantity=1,
                    price=Decimal("3500"),
                ),
                Trade(
                    trade_id="T-SYN-B",
                    order_id="O-SYN-1",
                    contract="SHFE.rb2701",
                    side="BUY",
                    offset="OPEN",
                    quantity=1,
                    price=Decimal("3500"),
                ),
            ],
        )
        sync_account_trades(st, "SHFE.rb2701", acct_dup, trading_day="2026-12-21")
        self.assertEqual(
            sum(f["quantity"] for f in st["fills"] if f.get("order_id") == "O-SYN-1"),
            2,
        )

        # Real-first then synthetic for same order_id => NO duplicate lot in fills
        sync_account_trades(
            st,
            "SHFE.rb2701",
            _acct(
                positions=[],
                orders=[],
                trades=[
                    Trade(
                        trade_id="T-REAL-FIRST",
                        order_id="O-RF-1",
                        contract="SHFE.rb2701",
                        side="BUY",
                        offset="OPEN",
                        quantity=1,
                        price=Decimal("3500"),
                    )
                ],
            ),
            trading_day="2026-12-21",
        )
        apply_order_fill_to_state(
            st,
            contract_id="SHFE.rb2701",
            side="BUY",
            offset="OPEN",
            filled_qty=1,
            trading_day="2026-12-21",
            trade_key="ord-O-RF-1",
            order_id="O-RF-1",
            update_position=False,
        )
        self.assertEqual(
            sum(f["quantity"] for f in st["fills"] if f.get("order_id") == "O-RF-1"),
            1,
        )

    def test_m3_target_max_shrink_on_manual_close_and_two_snapshot_same_dir_excess_converge(self) -> None:
        spec = {
            "contract_id": "SHFE.rb2701",
            "open_offset": "20",
            "stop_offset": "10",
            "profit_offset": "20",
            "tick_size": "1",
            "multiplier": "10",
            "order_volume": 1,
        }
        wall_iso = "2026-12-21T14:30:00+08:00"

        # A) Manual close shrinks target_max_qty from 2 -> 1 without re-opening
        st_shrink = default_symbol_state()
        st_shrink["position"] = {
            "direction": "LONG",
            "target_max_qty": 2,
            "actual_qty": 2,
            "theory": "3500",
            "stop": "10",
            "profit": "20",
            "peak": "0",
            "protected": False,
            "half_stage": 0,
            "exit_target": None,
            "entry_kind": "NORMAL_ENTRY",
        }
        acct_manual = _acct(
            positions=[Position(contract="SHFE.rb2701", direction="LONG", today_qty=1, yesterday_qty=0, total_qty=1)],
            orders=[],
            trades=[],
        )
        warns = reconcile_symbol_state(st_shrink, "SHFE.rb2701", acct_manual, trading_day="2026-12-21")
        self.assertTrue(any("TARGET_MAX_SHRUNK:2->1" in w for w in warns))
        self.assertEqual(st_shrink["position"]["actual_qty"], 1)
        self.assertEqual(st_shrink["position"]["target_max_qty"], 1)

        # B) Same-direction excess requires 2 consecutive complete snapshots before auto-converging
        st_exc = default_symbol_state()
        st_exc["position"] = {
            "direction": "LONG",
            "target_max_qty": 1,
            "actual_qty": 1,
            "theory": "3500",
            "stop": "10",
            "profit": "20",
            "peak": "0",
            "protected": False,
            "half_stage": 0,
            "exit_target": None,
            "entry_kind": "NORMAL_ENTRY",
        }
        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        bridge.seed_position("SHFE.rb2701", "LONG", today_qty=2)

        # Snapshot 1: actual=2 > target_max=1 -> does NOT inflate target_max, does NOT converge yet
        out1, res1 = run_once(
            state=st_exc,
            snapshot=_quote("SHFE.rb2701", 3502.0, wall_iso),
            account=bridge.get_account(),
            frame={"wall_time": wall_iso},
            spec=spec,
            settings={"block_trading_breaks": False},
            bridge=bridge,
            session_window=_session(),
            contract_id="SHFE.rb2701",
            allow_convergence=True,
            check_execution_allowed=lambda: (True, "OK"),
        )
        self.assertIsNone(res1)
        self.assertEqual(st_exc["position"]["target_max_qty"], 1)
        self.assertEqual(st_exc["position"]["actual_qty"], 2)
        self.assertEqual(st_exc["same_dir_excess_confirm_count"], 1)

        # Snapshot 2: confirmed -> auto-dispatches CONVERGE_EXCESS_POS for 1 excess lot
        out2, res2 = run_once(
            state=st_exc,
            snapshot=_quote("SHFE.rb2701", 3502.0, wall_iso),
            account=bridge.get_account(),
            frame={"wall_time": wall_iso},
            spec=spec,
            settings={"block_trading_breaks": False},
            bridge=bridge,
            session_window=_session(),
            contract_id="SHFE.rb2701",
            allow_convergence=True,
            check_execution_allowed=lambda: (True, "OK"),
        )
        self.assertEqual(out2["decision"]["reason"], "CONVERGE_EXCESS_POS")
        self.assertEqual(out2["decision"]["excess_kind"], "SAME_DIR")
        self.assertEqual(out2["decision"]["lots"], 1)
        self.assertIsNotNone(res2)
        self.assertTrue(res2.ok)

    def test_m3_state_migration_protect_and_view_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "state.json"
            p.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "symbols": {
                            "SHFE.rb2701": {
                                "position": {
                                    "direction": "LONG",
                                    "owned": 2,
                                    "theory": "3500",
                                    "stop": "10",
                                    "profit": "20",
                                    "peak": "0",
                                    "protected": False,
                                    "half_stage": 0,
                                    "exit_target": None,
                                }
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            loaded = StateStore(p).load()
            pos = loaded["SHFE.rb2701"]["position"]
            self.assertNotIn("owned", pos)
            self.assertEqual(pos["target_max_qty"], 2)
            self.assertEqual(pos["actual_qty"], 2)

            # protect() uses actual_qty
            updated, events = protect(
                pos,
                {"last": "3485"},
                {
                    "protect_80_enabled": False,
                    "half_close_enabled": False,
                    "half_stage2_trigger_ratio": "0.75",
                    "trailing_activate_ratio": "0",
                },
                {"half_close_ratio": "0.5"},
            )
            self.assertEqual(updated["exit_target"], 0)
            self.assertTrue(any(ev["reason"] == "STOP_LOSS" for ev in events))

            # view_state renders actual/cap when they diverge
            row = derive_symbol_row_update(
                {"contract_id": "SHFE.rb2701", "enabled": True, "open_offset": "20", "stop_offset": "10"},
                {
                    "last": "3502",
                    "outcome": {"decision": {"reason": "HOLD_PROTECT"}},
                    "strategy_state": {"position": {"direction": "LONG", "actual_qty": 2, "target_max_qty": 1}},
                },
                engine_running=True,
            )
            self.assertEqual(row[2], "多 2/1")


if __name__ == "__main__":
    unittest.main()
