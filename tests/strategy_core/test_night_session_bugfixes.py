"""Regression tests for bugs discovered during 2026-12-17 live WH6 night-session run."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from bridges.mock import MockBridge
from contracts import (
    AccountSnapshot,
    BridgeError,
    ExecutionResult,
    MarketQuote,
    Order,
    OrderIntent,
    OrderStatus,
    Position,
)
from strategy_core.runtime.runner import run_once
from strategy_core.scheduling.sessions import resolve_session_window
from strategy_core.state.reconcile import reconcile_symbol_state
from strategy_core.state.store import default_symbol_state

_BEIJING = timezone(timedelta(hours=8))


class _FailingBridge(MockBridge):
    """Bridge that raises BridgeError on submit_order and cancel_order."""

    def submit_order(
        self,
        intent: OrderIntent,
        *,
        before_send_boundary=None,
        check_execution_allowed=None,
    ) -> ExecutionResult:
        del before_send_boundary, check_execution_allowed
        raise BridgeError("未找到 zn2702 空 仓，拒绝平仓", code="E_WH6_SAFETY")

    def cancel_order(
        self,
        order_id: str,
        *,
        before_cancel_boundary=None,
        check_execution_allowed=None,
    ) -> ExecutionResult:
        del before_cancel_boundary, check_execution_allowed
        raise BridgeError(f"撤单失败: {order_id}", code="E_WH6_SAFETY")


class _RecordingBridge(MockBridge):
    """Bridge that records all submitted OrderIntents."""

    def __init__(self) -> None:
        super().__init__(auto_fill=True, dry_run=False)
        self.recorded_intents: list[OrderIntent] = []

    def submit_order(
        self,
        intent: OrderIntent,
        *,
        before_send_boundary=None,
        check_execution_allowed=None,
    ) -> ExecutionResult:
        self.recorded_intents.append(intent)
        return super().submit_order(
            intent,
            before_send_boundary=before_send_boundary,
            check_execution_allowed=check_execution_allowed,
        )


class NightSessionBugfixTests(unittest.TestCase):
    def test_night_session_close_times_by_product(self) -> None:
        now = datetime(2026, 12, 17, 0, 35, tzinfo=_BEIJING)

        cu = resolve_session_window("SHFE.cu2701", now)
        self.assertEqual(cu.trading_day, "2026-12-17")
        self.assertEqual(cu.session_close, "2026-12-17T01:00:00+08:00")

        au = resolve_session_window("SHFE.au2702", now)
        self.assertEqual(au.session_close, "2026-12-17T02:30:00+08:00")

        sc = resolve_session_window("INE.sc2701", now)
        self.assertEqual(sc.session_close, "2026-12-17T02:30:00+08:00")

        ru = resolve_session_window("SHFE.ru2701", now)
        self.assertEqual(ru.session_close, "2026-12-16T23:00:00+08:00")

    def test_reconcile_clears_position_when_reduce_fill_precedes_position_refresh(self) -> None:
        state = default_symbol_state()
        state["position"] = {
            "direction": "SHORT",
            "owned": 1,
            "theory": "23045.0",
            "stop": "25.0",
            "profit": "35.0",
            "peak": "75.0",
            "protected": True,
            "half_stage": 0,
            "exit_target": 0,
        }
        state["pending_order"] = {
            "child_order_id": "cid-1",
            "client_order_id": "cid-1",
            "order_id": "2L3S268176",
            "native_id": "2L3S268176",
            "contract_id": "SHFE.zn2702",
            "effect": "REDUCE",
            "direction": "SHORT",
            "native_offset": "CLOSETODAY",
            "original_qty": 1,
            "filled_qty": 0,
            "reported_fill_qty": 0,
            "status": "UNKNOWN",
            "trading_day": "2026-12-17",
        }
        # Stale WH6 snapshot: order table already shows FILLED, position table still shows SHORT 1
        account = AccountSnapshot(
            captured_at=datetime(2026, 12, 17, 0, 30, 55, tzinfo=_BEIJING),
            equity=Decimal("920000"),
            available=Decimal("800000"),
            risk_ratio=Decimal("0.1"),
            positions=[
                Position(
                    contract="SHFE.zn2702",
                    direction="SHORT",
                    total_qty=1,
                    today_qty=1,
                    yesterday_qty=0,
                )
            ],
            orders=[
                Order(
                    order_id="2L3S268176",
                    contract="SHFE.zn2702",
                    side="BUY",
                    offset="CLOSE_TODAY",
                    quantity=1,
                    filled_quantity=1,
                    status=OrderStatus.FILLED,
                )
            ],
        )

        reconcile_symbol_state(state, "SHFE.zn2702", account, trading_day="2026-12-17")
        self.assertIsNone(state["pending_order"])
        self.assertIsNone(state["position"])

    def test_reconcile_reduce_fill_and_empty_pos_same_snapshot_no_false_drift_warning(self) -> None:
        """Normal close fill reaching FILLED + empty broker position in the same snapshot must not warn STATE_DRIFT_NO_POS."""
        state = default_symbol_state()
        state["position_cycle_id"] = "cyc-ord-2L3H752407"
        state["position"] = {
            "direction": "LONG",
            "owned": 1,
            "theory": "588.1",
            "stop": "0.5",
            "profit": "0.6",
            "peak": "0.7",
            "protected": True,
            "half_stage": 0,
            "exit_target": 0,
        }
        state["pending_order"] = {
            "order_id": "2L3H752480",
            "client_order_id": "cid-close-tp",
            "direction": "LONG",
            "effect": "REDUCE",
            "quantity": 1,
            "status": "SUBMITTED",
            "submitted_at": 1700000000.0,
            "trading_day": "2026-12-18",
        }
        account = AccountSnapshot(
            captured_at=datetime(2026, 12, 18, 14, 57, 41, tzinfo=_BEIJING),
            equity=Decimal("919142"),
            available=Decimal("919142"),
            risk_ratio=Decimal("0.00"),
            positions=[],
            orders=[
                Order(
                    order_id="2L3H752480",
                    contract="INE.sc2701",
                    side="SELL",
                    offset="CLOSE_TODAY",
                    quantity=1,
                    filled_quantity=1,
                    status=OrderStatus.FILLED,
                )
            ],
        )
        warnings = reconcile_symbol_state(state, "INE.sc2701", account, trading_day="2026-12-18")
        self.assertIsNone(state["position"])
        self.assertIsNone(state["pending_order"])
        self.assertIsNone(state["position_cycle_id"])
        self.assertIn("PENDING_TERMINAL:2L3H752480:FILLED", warnings)
        self.assertFalse(any(w.startswith("STATE_DRIFT_NO_POS:") for w in warnings), warnings)
        self.assertEqual(len(state["fills"]), 1)
        self.assertEqual(state["fills"][0].get("position_cycle_id"), "cyc-ord-2L3H752407")

        # True external/manual close with no filled close order requires 2 independent snapshots
        # before clearing local position and emitting STATE_DRIFT_NO_POS.
        drift_state = default_symbol_state()
        drift_state["position"] = {"direction": "LONG", "owned": 1}
        drift_warnings_1 = reconcile_symbol_state(
            drift_state,
            "INE.sc2701",
            AccountSnapshot(
                captured_at=datetime(2026, 12, 18, 14, 58, 0, tzinfo=_BEIJING),
                equity=Decimal("919142"),
                available=Decimal("919142"),
                risk_ratio=Decimal("0.00"),
                positions=[],
                orders=[],
                extra={"positions_complete": True, "orders_complete": True, "captured_mono": 100.0},
            ),
            trading_day="2026-12-18",
        )
        self.assertIn("STATE_DRIFT_NO_POS_PENDING:INE.sc2701:LONG:1/2", drift_warnings_1)
        self.assertIsNotNone(drift_state["position"])

        drift_warnings_2 = reconcile_symbol_state(
            drift_state,
            "INE.sc2701",
            AccountSnapshot(
                captured_at=datetime(2026, 12, 18, 14, 58, 2, tzinfo=_BEIJING),
                equity=Decimal("919142"),
                available=Decimal("919142"),
                risk_ratio=Decimal("0.00"),
                positions=[],
                orders=[],
                extra={"positions_complete": True, "orders_complete": True, "captured_mono": 102.0},
            ),
            trading_day="2026-12-18",
        )
        self.assertIn("STATE_DRIFT_NO_POS:INE.sc2701:LONG", drift_warnings_2)
        self.assertIsNone(drift_state["position"])

    def test_bridge_error_returns_rejected_without_crashing_runner(self) -> None:
        state = default_symbol_state()
        state["position"] = {
            "direction": "SHORT",
            "owned": 1,
            "theory": "23045.0",
            "stop": "25.0",
            "profit": "35.0",
            "peak": "0",
            "protected": False,
            "half_stage": 0,
            "exit_target": 0,
        }
        snap = SimpleNamespace(
            contract_id="SHFE.zn2702",
            last="23080",
            bid1="23075",
            ask1="23080",
            day_high="23245",
            day_low="22960",
            upper_limit="24500",
            lower_limit="21500",
            source_time_utc="2026-12-16T16:35:00Z",
            tick_size="5",
        )
        account = AccountSnapshot(
            captured_at=datetime(2026, 12, 17, 0, 30, 55, tzinfo=_BEIJING),
            equity=Decimal("920000"),
            available=Decimal("800000"),
            risk_ratio=Decimal("0.1"),
            positions=[
                Position(
                    contract="SHFE.zn2702",
                    direction="SHORT",
                    total_qty=1,
                    today_qty=1,
                    yesterday_qty=0,
                )
            ],
            orders=[],
        )
        spec = {
            "contract_id": "SHFE.zn2702",
            "tick_size": "5",
            "multiplier": "5",
            "open_offset": "200",
            "stop_offset": "25",
            "profit_offset": "35",
            "order_volume": 1,
        }
        outcome, res = run_once(
            state=state,
            snapshot=snap,
            account=account,
            frame={"wall_time": "2026-12-17T00:35:00+08:00"},
            spec=spec,
            settings={},
            bridge=_FailingBridge(dry_run=False),
            multiplier="5",
            contract_id="SHFE.zn2702",
        )
        self.assertIsNotNone(res)
        assert res is not None
        self.assertFalse(res.ok)
        self.assertEqual(res.status, OrderStatus.REJECTED)
        self.assertIn("拒绝平仓", res.reason)

    def test_stop_loss_uses_opponent_price_type(self) -> None:
        state = default_symbol_state()
        state["position"] = {
            "direction": "SHORT",
            "owned": 1,
            "theory": "784.0",
            "stop": "0.5",
            "profit": "0.7",
            "peak": "0",
            "protected": False,
            "half_stage": 0,
            "exit_target": None,
        }
        snap = SimpleNamespace(
            contract_id="SHFE.au2702",
            last="784.60",
            bid1="784.58",
            ask1="784.62",
            day_high="792.50",
            day_low="783.36",
            upper_limit="820.00",
            lower_limit="740.00",
            source_time_utc="2026-12-16T16:46:52Z",
            tick_size="0.02",
        )
        account = AccountSnapshot(
            captured_at=datetime(2026, 12, 17, 0, 30, 55, tzinfo=_BEIJING),
            equity=Decimal("920000"),
            available=Decimal("800000"),
            risk_ratio=Decimal("0.1"),
            positions=[
                Position(
                    contract="SHFE.au2702",
                    direction="SHORT",
                    total_qty=1,
                    today_qty=1,
                    yesterday_qty=0,
                )
            ],
            orders=[],
        )
        spec = {
            "contract_id": "SHFE.au2702",
            "tick_size": "0.02",
            "multiplier": "1000",
            "open_offset": "8.5",
            "stop_offset": "0.50",
            "profit_offset": "0.70",
            "order_volume": 1,
        }
        bridge = _RecordingBridge()
        outcome, res = run_once(
            state=state,
            snapshot=snap,
            account=account,
            frame={"wall_time": "2026-12-17T00:46:52+08:00"},
            spec=spec,
            settings={},
            bridge=bridge,
            multiplier="1000",
            contract_id="SHFE.au2702",
        )
        self.assertEqual(outcome["decision"]["reason"], "STOP_LOSS")
        self.assertEqual(len(bridge.recorded_intents), 1)
        self.assertEqual(bridge.recorded_intents[0].price_type, "OPPONENT")
        self.assertIsNone(bridge.recorded_intents[0].price)

    def test_wh6_click_hwnd_uses_async_post_message(self) -> None:
        from bridges.wh6 import executor as wh6_exec

        with (
            patch.object(wh6_exec.win32gui, "PostMessage") as mock_post,
            patch.object(wh6_exec.win32gui, "SendMessage") as mock_send,
        ):
            wh6_exec._click_hwnd(12345)
            mock_post.assert_called_once_with(12345, wh6_exec.win32con.BM_CLICK, 0, 0)
            mock_send.assert_not_called()

    def test_trading_break_blocks_commodity_1015_to_1030_but_allows_cffex(self) -> None:
        from strategy_core.scheduling.sessions import is_in_trading_break

        t_break = datetime(2026, 12, 17, 10, 26, 10, tzinfo=_BEIJING)
        t_open = datetime(2026, 12, 17, 10, 30, 0, tzinfo=_BEIJING)
        self.assertTrue(is_in_trading_break("CZCE.MA705", t_break))
        self.assertTrue(is_in_trading_break("INE.sc2701", t_break))
        self.assertFalse(is_in_trading_break("CFFEX.IF2701", t_break))
        self.assertFalse(is_in_trading_break("CZCE.MA705", t_open))

        state = default_symbol_state()
        snap = SimpleNamespace(
            contract_id="CZCE.MA705",
            last="2887",
            bid1="2886",
            ask1="2887",
            day_high="2889",
            day_low="2830",
            upper_limit="3100",
            lower_limit="2600",
            source_time_utc="2026-12-17T02:26:10Z",
            tick_size="1",
        )
        account = AccountSnapshot(
            captured_at=t_break,
            equity=Decimal("920000"),
            available=Decimal("800000"),
            risk_ratio=Decimal("0.1"),
            positions=[],
            orders=[],
        )
        spec = {
            "contract_id": "CZCE.MA705",
            "tick_size": "1",
            "multiplier": "10",
            "open_offset": "52",
            "stop_offset": "3",
            "profit_offset": "4",
            "order_volume": 1,
        }
        bridge = _RecordingBridge()
        outcome, res = run_once(
            state=state,
            snapshot=snap,
            account=account,
            frame={"wall_time": t_break.isoformat()},
            spec=spec,
            settings={},
            bridge=bridge,
            multiplier="10",
            contract_id="CZCE.MA705",
        )
        self.assertEqual(outcome["decision"]["reason"], "TRADING_BREAK")
        self.assertIsNone(res)
        self.assertEqual(len(bridge.recorded_intents), 0)

    def test_exit_retry_respects_cooldown_throttle(self) -> None:
        state = default_symbol_state()
        state["position"] = {
            "direction": "LONG",
            "owned": 1,
            "theory": "2882",
            "stop": "3",
            "profit": "4",
            "peak": "5",
            "protected": True,
            "half_stage": 0,
            "exit_target": 0,
        }
        snap = SimpleNamespace(
            contract_id="CZCE.MA705",
            last="2887",
            bid1="2886",
            ask1="2887",
            day_high="2889",
            day_low="2830",
            upper_limit="3100",
            lower_limit="2600",
            source_time_utc="2026-12-17T02:31:00Z",
            tick_size="1",
        )
        account = AccountSnapshot(
            captured_at=datetime(2026, 12, 17, 10, 31, 0, tzinfo=_BEIJING),
            equity=Decimal("920000"),
            available=Decimal("800000"),
            risk_ratio=Decimal("0.1"),
            positions=[Position(contract="CZCE.MA705", direction="LONG", total_qty=1, today_qty=1, yesterday_qty=0)],
            orders=[],
        )
        spec = {
            "contract_id": "CZCE.MA705",
            "tick_size": "1",
            "multiplier": "10",
            "open_offset": "52",
            "stop_offset": "3",
            "profit_offset": "4",
            "order_volume": 1,
        }
        bridge = _FailingBridge(dry_run=False)
        out1, res1 = run_once(
            state=state,
            snapshot=snap,
            account=account,
            frame={"wall_time": "2026-12-17T10:31:00+08:00"},
            spec=spec,
            settings={"exit_retry_cooldown_seconds": 10.0},
            bridge=bridge,
            multiplier="10",
            contract_id="CZCE.MA705",
        )
        self.assertEqual(out1["decision"]["reason"], "EXIT_RETRY")
        self.assertIsNotNone(res1)

        out2, res2 = run_once(
            state=state,
            snapshot=snap,
            account=account,
            frame={"wall_time": "2026-12-17T10:31:01+08:00"},
            spec=spec,
            settings={"exit_retry_cooldown_seconds": 10.0},
            bridge=bridge,
            multiplier="10",
            contract_id="CZCE.MA705",
        )
        self.assertEqual(out2["decision"]["reason"], "EXIT_RETRY_COOLDOWN")
        self.assertIsNone(res2)

    def test_consecutive_open_rejects_backoff_and_trip_day_stop(self) -> None:
        from strategy_core.state.reconcile import record_open_reject

        state = default_symbol_state()
        for idx in range(1, 5):
            count = record_open_reject(state, now_ts=1000.0)
            self.assertEqual(count, idx)
            self.assertFalse(state["day_stop"])
            self.assertGreater(state["reject_cooldown_until"], 1000.0)

        count = record_open_reject(state, now_ts=1000.0)
        self.assertEqual(count, 5)
        self.assertTrue(state["day_stop"])
        self.assertIn("连续拒单", state["day_stop_reason"])

    def test_ensure_account_window_rechecks_after_restore_without_ctrl_tilde(self) -> None:
        from bridges.wh6 import window as wh6_win

        fake_info = SimpleNamespace(pid=22016, main_hwnd=99999)
        with (
            patch.object(wh6_win, "verify_simulation_process", return_value=fake_info),
            patch.object(wh6_win, "find_account_window", side_effect=[None, 134198]),
            patch.object(wh6_win, "restore_and_focus") as mock_restore,
            patch.object(wh6_win.win32api, "keybd_event") as mock_keybd,
            patch.object(wh6_win.time, "sleep"),
        ):
            hwnd = wh6_win.ensure_account_window(22016, open_if_missing=True)
            self.assertEqual(hwnd, 134198)
            mock_restore.assert_called_once_with(99999)
            mock_keybd.assert_not_called()


if __name__ == "__main__":
    unittest.main()
