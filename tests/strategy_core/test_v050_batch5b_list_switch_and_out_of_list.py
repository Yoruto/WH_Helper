"""Regression tests for v0.5.0 Batch 5B (S05 §1): A1 list-switch day_stop retention & A2 out-of-list convergence."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from bridges.mock import MockBridge
from contracts import AccountSnapshot, Order, OrderStatus, Position
from strategy_core.market.ctp_market import InMemoryAuxMarketFeedClient
from strategy_core.market.market_data import MarketQuoteSnapshot
from strategy_core.runtime import MultiSymbolRunner, default_symbol_spec, default_trade_settings
from strategy_core.state import StateStore, default_symbol_state

_BJ = timezone(timedelta(hours=8))
_AO_CID = "SHFE.ao2702"
_AG_CID = "SHFE.ag2702"


def _ao_spec() -> dict:
    return default_symbol_spec() | {
        "contract_id": _AO_CID,
        "wh6_code": "ao2702",
        "tick_size": "1",
        "multiplier": "20",
        "open_offset": "20",
        "stop_offset": "15",
        "profit_offset": "40",
        "order_volume": 7,
    }


def _ag_spec() -> dict:
    return default_symbol_spec() | {
        "contract_id": _AG_CID,
        "wh6_code": "ag2702",
        "tick_size": "1",
        "multiplier": "15",
        "open_offset": "164",
        "stop_offset": "40",
        "profit_offset": "144",
        "order_volume": 1,
    }


def _ao_quote(dt: datetime, *, trading_day: str = "2026-12-23") -> MarketQuoteSnapshot:
    return MarketQuoteSnapshot(
        contract_id=_AO_CID,
        source="CTP",
        source_instance="test",
        source_epoch=1,
        recv_seq=1,
        trading_day=trading_day,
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


class TestBatch5BListSwitchAndOutOfList(unittest.TestCase):
    # ------------------------------------------------------------------
    # A1: Five rejects -> day_stop=True -> switch watchlist -> switch back
    # ------------------------------------------------------------------
    def test_a1_day_stop_survives_same_day_watchlist_switch_and_resets_next_day(self) -> None:
        settings = default_trade_settings() | {
            "max_daily_orders": 20,
            "no_open_after_open": False,
        }
        with tempfile.TemporaryDirectory() as tmp:
            base_state_path = Path(tmp) / "base_state.json"
            bridge = MockBridge(auto_fill=True, equity=Decimal("1000000"), available=Decimal("850000"))
            bridge.connect()
            feed = InMemoryAuxMarketFeedClient()
            runner = MultiSymbolRunner(
                symbols=[_ao_spec()],
                settings=settings,
                bridge=bridge,
                market_feed=feed,
                state_path=base_state_path,
            )
            reject_times = [
                datetime(2026, 12, 23, 9, 10, 0, tzinfo=_BJ),
                datetime(2026, 12, 23, 9, 16, 0, tzinfo=_BJ),
                datetime(2026, 12, 23, 9, 22, 0, tzinfo=_BJ),
                datetime(2026, 12, 23, 9, 28, 0, tzinfo=_BJ),
                datetime(2026, 12, 23, 9, 34, 0, tzinfo=_BJ),
            ]
            for dt in reject_times:
                bridge.set_next_rejection("SIM_BROKER_REJECT")
                feed.inject_snapshot(_ao_quote(dt))
                with patch("time.time", return_value=dt.timestamp()):
                    runner.step(now=dt)
            self.assertEqual(len(bridge.submitted_intents), 5)
            self.assertTrue(runner.state_by_symbol[_AO_CID]["day_stop"])
            runner.stop()

            # Control group: direct restart with same watchlist -> still stopped at 10:00
            ctrl_state = Path(tmp) / "ctrl_state.json"
            shutil.copy2(base_state_path, ctrl_state)
            b_ctrl = MockBridge(auto_fill=True, equity=Decimal("1000000"), available=Decimal("850000"))
            b_ctrl.connect()
            f_ctrl = InMemoryAuxMarketFeedClient()
            r_ctrl = MultiSymbolRunner(
                symbols=[_ao_spec()],
                settings=settings,
                bridge=b_ctrl,
                market_feed=f_ctrl,
                state_path=ctrl_state,
            )
            t_1000 = datetime(2026, 12, 23, 10, 0, 0, tzinfo=_BJ)
            f_ctrl.inject_snapshot(_ao_quote(t_1000))
            with patch("time.time", return_value=t_1000.timestamp()):
                r_ctrl.step(now=t_1000)
            self.assertEqual(len(b_ctrl.submitted_intents), 0)
            self.assertTrue(r_ctrl.state_by_symbol[_AO_CID]["day_stop"])
            r_ctrl.stop()

            # Experiment group: switch to night list without ao2702 at 09:44, run step, stop, switch back
            exp_state = Path(tmp) / "exp_state.json"
            shutil.copy2(base_state_path, exp_state)
            b_night = MockBridge(auto_fill=True, equity=Decimal("1000000"), available=Decimal("850000"))
            b_night.connect()
            f_night = InMemoryAuxMarketFeedClient()
            r_night = MultiSymbolRunner(
                symbols=[_ag_spec()],
                settings=settings,
                bridge=b_night,
                market_feed=f_night,
                state_path=exp_state,
            )
            r_night._pending_reconcile_interval = 0.0
            t_0944 = datetime(2026, 12, 23, 9, 44, 0, tzinfo=_BJ)
            with patch("time.time", return_value=t_0944.timestamp()):
                r_night.step(now=t_0944)
            r_night.stop()

            # Switch back to ao2702 on same trading day -> MUST remain day_stop=True, 0 new attempts
            b_back = MockBridge(auto_fill=True, equity=Decimal("1000000"), available=Decimal("850000"))
            b_back.connect()
            f_back = InMemoryAuxMarketFeedClient()
            r_back = MultiSymbolRunner(
                symbols=[_ao_spec()],
                settings=settings,
                bridge=b_back,
                market_feed=f_back,
                state_path=exp_state,
            )
            f_back.inject_snapshot(_ao_quote(t_1000))
            with patch("time.time", return_value=t_1000.timestamp()):
                r_back.step(now=t_1000)
            self.assertEqual(
                len(b_back.submitted_intents),
                0,
                "Same-day watchlist round-trip must NOT wipe day_stop and allow a 6th attempt",
            )
            self.assertTrue(r_back.state_by_symbol[_AO_CID]["day_stop"])
            r_back.stop()

            # Next trading day (2026-12-24 10:00) -> day_stop resets cleanly per trading-day roll
            b_next = MockBridge(auto_fill=True, equity=Decimal("1000000"), available=Decimal("850000"))
            b_next.connect()
            f_next = InMemoryAuxMarketFeedClient()
            r_next = MultiSymbolRunner(
                symbols=[_ao_spec()],
                settings=settings,
                bridge=b_next,
                market_feed=f_next,
                state_path=exp_state,
            )
            t_next = datetime(2026, 12, 24, 10, 0, 0, tzinfo=_BJ)
            f_next.inject_snapshot(_ao_quote(t_next, trading_day="2026-12-24"))
            with patch("time.time", return_value=t_next.timestamp()):
                r_next.step(now=t_next)
            self.assertEqual(len(b_next.submitted_intents), 1)
            r_next.stop()

    def test_a1_cross_day_month_stop_retained_across_day_roll_when_out_of_list(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            st = default_symbol_state()
            st["trading_day"] = "2026-12-23"
            st["month_stop"] = "2026-12"
            st["stop_days"] = ["2026-12-21", "2026-12-22", "2026-12-23"]
            StateStore(state_path).save({_AO_CID: st})

            bridge = MockBridge(auto_fill=True)
            bridge.connect()
            runner = MultiSymbolRunner(
                symbols=[_ag_spec()],
                settings=default_trade_settings(),
                bridge=bridge,
                market_feed=InMemoryAuxMarketFeedClient(),
                state_path=state_path,
            )
            runner._pending_reconcile_interval = 0.0
            runner.step(now=datetime(2026, 12, 24, 10, 0, 0, tzinfo=_BJ))
            self.assertIn(_AO_CID, runner.state_by_symbol)
            self.assertEqual(runner.state_by_symbol[_AO_CID]["month_stop"], "2026-12")
            runner.stop()

    # ------------------------------------------------------------------
    # A2: Out-of-list 7-lot SHORT position converges regardless of history
    # ------------------------------------------------------------------
    def _run_a2_scenario(
        self, *, with_history: bool, running: bool, existing_close_order_qty: int = 0
    ) -> tuple[int, list]:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            if with_history:
                st = default_symbol_state()
                st["trading_day"] = "2026-12-23"
                st["position"] = {
                    "direction": "SHORT",
                    "actual_qty": 7,
                    "target_max_qty": 7,
                    "theory": "2657",
                    "stop": "15",
                    "profit": "40",
                    "peak": "0",
                    "protected": False,
                    "half_stage": 0,
                    "exit_target": None,
                }
                StateStore(state_path).save({_AO_CID: st})

            bridge = MockBridge(auto_fill=True, equity=Decimal("1000000"), available=Decimal("850000"))
            bridge.connect()
            bridge.seed_position(_AO_CID, "SHORT", today_qty=7, yesterday_qty=0, avg_price=Decimal("2657"))

            if existing_close_order_qty > 0:
                # Seed an active reduce order directly in mock orders so reservations deduct it
                orig_get_acct = bridge.get_account

                def _acct_with_open_close() -> AccountSnapshot:
                    snap = orig_get_acct()
                    orders = list(snap.orders or [])
                    orders.append(
                        Order(
                            order_id="EXT-CLOSE-2",
                            contract=_AO_CID,
                            side="BUY",
                            offset="CLOSE_TODAY",
                            quantity=existing_close_order_qty,
                            filled_quantity=0,
                            status=OrderStatus.SUBMITTED,
                        )
                    )
                    return AccountSnapshot(
                        captured_at=snap.captured_at,
                        equity=snap.equity,
                        available=snap.available,
                        risk_ratio=snap.risk_ratio,
                        margin=snap.margin,
                        frozen_margin=snap.frozen_margin,
                        positions=snap.positions,
                        orders=orders,
                        trades=snap.trades,
                        extra=dict(snap.extra or {}),
                    )

                bridge.get_account = _acct_with_open_close  # type: ignore[method-assign]

            runner = MultiSymbolRunner(
                symbols=[_ag_spec()],  # ao2702 is NOT in monitored list
                settings=default_trade_settings(),
                bridge=bridge,
                market_feed=InMemoryAuxMarketFeedClient(),
                state_path=state_path,
                check_execution_allowed=(lambda: (True, "OK")) if running else (lambda: (False, "USER_STOPPED")),
            )
            runner._pending_reconcile_interval = 0.0

            times = [
                datetime(2026, 12, 23, 10, 0, 3, tzinfo=_BJ),
                datetime(2026, 12, 23, 10, 0, 9, tzinfo=_BJ),
                datetime(2026, 12, 23, 10, 2, 0, tzinfo=_BJ),
            ]
            for dt in times:
                runner.step(now=dt)

            rem_qty = sum(p.total_qty for p in bridge.get_positions() if p.contract == _AO_CID)
            runner.stop()
            return rem_qty, list(bridge.submitted_intents)

    def test_a2_out_of_list_position_converges_with_and_without_history_and_zero_when_stopped(self) -> None:
        # 1) Without history, running -> flattens all 7 lots, total closed == 7
        rem_no_hist, intents_no_hist = self._run_a2_scenario(with_history=False, running=True)
        self.assertEqual(rem_no_hist, 0)
        self.assertEqual(sum(i.quantity for i in intents_no_hist), 7)

        # 2) With historical managed position, running -> MUST also flatten all 7 lots (no unprotected hold!)
        rem_hist, intents_hist = self._run_a2_scenario(with_history=True, running=True)
        self.assertEqual(rem_hist, 0, "Out-of-list position with local history must converge to 0 when running")
        self.assertEqual(sum(i.quantity for i in intents_hist), 7)

        # 3) With history, stopped -> ZERO orders, position untouched
        rem_stop, intents_stop = self._run_a2_scenario(with_history=True, running=False)
        self.assertEqual(rem_stop, 7)
        self.assertEqual(intents_stop, [])

        # 4) With history and 2-lot active close reservation -> only dispatches 5 lots (respects reservation)
        rem_res, intents_res = self._run_a2_scenario(with_history=True, running=True, existing_close_order_qty=2)
        self.assertEqual(rem_res, 2)
        self.assertEqual(sum(i.quantity for i in intents_res), 5)


if __name__ == "__main__":
    unittest.main()
