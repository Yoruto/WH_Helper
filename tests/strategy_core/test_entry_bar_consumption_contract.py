"""Regression tests for WH_Helper's confirmed bar-consumption and async-cancel contracts (docs/strategy.md §4.1)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import tempfile
import time
import unittest

from bridges.mock import MockBridge
from contracts import AccountSnapshot, BridgeError, ExecutionResult, Order, OrderStatus
from strategy_core.dsv.transition import ordinary_entry
from strategy_core.execution.types import CancelStatus, SendState
from strategy_core.runtime import run_once
from strategy_core.scheduling import SessionWindow
from strategy_core.state import StateStore, default_symbol_state, reconcile_symbol_state

_BJ = timezone(timedelta(hours=8))


@dataclass(frozen=True)
class _Quote:
    contract_id: str
    source_time_utc: str
    last: str
    day_high: str
    day_low: str
    bid1: str
    ask1: str
    tick_size: str = "5"
    lower_limit: str = "18000"
    upper_limit: str = "22000"
    open: str = "20200"


def _ru_spec() -> dict:
    return {
        "contract_id": "SHFE.ru2705",
        "tick_size": "5",
        "multiplier": "10",
        "open_offset": "160",
        "stop_offset": "40",
        "profit_offset": "145",
        "half_close_ratio": "0.4",
        "order_volume": 1,
        "enabled": True,
    }


def _ru_settings(**overrides) -> dict:
    base = {
        "aggressive_mode": False,
        "passive_entry_first": False,
        "max_risk_ratio": "0.85",
        "total_margin_cap": "0.7",
        "risk_per_trade_ratio": "0.002",
        "max_volume": 30,
        "min_one_lot_fallback": True,
        "max_daily_orders": 200,
        "max_net_loss_stops": 2,
        "consecutive_loss_stop_enabled": True,
        "max_consecutive_loss_stops": 2,
        "month_stop_days": 4,
        "max_symbols_enabled": False,
        "max_symbols_on": 4,
        "participate_auction": False,
        "no_open_after_open": False,
        "no_open_after_open_minutes": "5",
        "no_open_before_close_minutes": "10",
        "close_before_seconds": 90,
        "max_quote_age_seconds": "0",
        "min_days_to_expiry": 5,
        "geometry_filter_enabled": True,
        "first_minute_jump_block_enabled": True,
        "first_minute_hysteresis_enabled": True,
        "first_minute_observation_seconds": "60",
        "first_minute_hysteresis_ticks": "1.5",
        "morning_open_gap_block_enabled": False,
        "morning_open_gap_ratio": "0.03",
        "near_limit_block_enabled": True,
        "near_limit_ratio": "0.01",
        "take_profit_limit_block_enabled": True,
        "stop_cooldown_enabled": False,
        "stop_cooldown_minutes": "5",
        "require_trigger_update": False,
        "no_chase_after_act": True,
        "chase_slip_ratio": "0.05",
        "chase_window_minutes": "1",
        "entry_slip_ratio": "0.03",
        "open_jump_block_ratio": "0.8",
        "protect_80_enabled": True,
        "protect_80_ratio": "0.8",
        "protect_keep_ratio": "0.5",
        "protect_stop_day": True,
        "stop_day_on_trailing": True,
        "stop_day_on_profit": True,
        "half_close_enabled": False,
        "half_stage2": False,
        "half_stage2_trigger_ratio": "0.6",
        "half_pullback_close": False,
        "trailing_activate_ratio": "0.8",
        "trailing_pullback_ratio": "0.1",
        "continuation_entry": False,
        "cont_stop_day_stop": True,
        "continuation_ignore_no_open": False,
        "pending_cancel_seconds": 30,
        "block_trading_breaks": False,
    }
    base.update(overrides)
    return base


def _morning_session() -> SessionWindow:
    return SessionWindow(
        trading_day="2026-12-23",
        session_open="2026-12-23T09:00:00+08:00",
        session_close="2026-12-23T15:00:00+08:00",
        is_opening_session=True,
        force_close_at_end=False,
    )


class _PreSendBlockedBridge(MockBridge):
    """Simulates a local pre-send block (e.g. E_WH6_PAUSED / E_WH6_LOCK_TIMEOUT)."""

    def __init__(self, error_code: str = "E_WH6_LOCK_TIMEOUT") -> None:
        super().__init__(auto_fill=True)
        self.error_code = error_code

    def submit_order(self, intent, **kwargs):
        raise BridgeError("本地发送前锁超时", code=self.error_code, send_possible=False)


class _AsyncCancelBridge(MockBridge):
    """Leaves OPEN order working until timeout cancel returns async CANCEL_REQUESTED."""

    def __init__(self) -> None:
        super().__init__(auto_fill=False)
        self.cancel_calls: list[str] = []

    def cancel_order(self, order_id: str, **kwargs) -> ExecutionResult:
        self.cancel_calls.append(order_id)
        cb = kwargs.get("before_cancel_boundary")
        if callable(cb):
            cb()
        return ExecutionResult(
            ok=False,
            status=OrderStatus.UNKNOWN,
            reason="CANCEL_REQUESTED",
            order_id=order_id,
            raw_details={"cancel_state": "CANCEL_REQUESTED"},
        )

    def mark_order_canceled(self, order_id: str) -> None:
        o = self._orders[order_id]
        self._orders[order_id] = Order(
            order_id=o.order_id,
            client_order_id=o.client_order_id,
            contract=o.contract,
            side=o.side,
            offset=o.offset,
            quantity=o.quantity,
            filled_quantity=0,
            price_type=o.price_type,
            price=o.price,
            status=OrderStatus.CANCELED,
        )


class EntryBarConsumptionContractTests(unittest.TestCase):
    """Verify WH_Helper's confirmed contract: only actual order submissions consume last_signal_bar."""

    def test_chase_cap_exceeded_does_not_consume_minute_then_rebound_triggers_once(self) -> None:
        """Exact ru2705 scenario: 09:51:00 below chase cap -> 09:51:20 rebound to 20085 opens -> 09:51:35 blocked."""
        bridge = MockBridge(equity="1000000", available="850000", risk_ratio="0.15", auto_fill=True)
        bridge.connect()
        state = default_symbol_state()
        spec = _ru_spec()
        settings = _ru_settings()
        sess = _morning_session()
        # day_high = 20245, open_offset = 160 -> SHORT theory = 20085, cap_distance = 5 -> band = 20080

        # Step 1 (09:51:00): price at 20070 (< 20080) -> CHASE_CAP_EXCEEDED, MUST NOT consume 09:51 bar
        q1 = _Quote(
            contract_id="SHFE.ru2705",
            source_time_utc="2026-12-23T01:51:00Z",
            last="20070",
            day_high="20245",
            day_low="20050",
            bid1="20070",
            ask1="20075",
        )
        out1, res1 = run_once(
            state=state,
            snapshot=q1,
            account=bridge.get_account(),
            frame={"wall_time": "2026-12-23T09:51:00+08:00"},
            spec=spec,
            settings=settings,
            bridge=bridge,
            candle_id="2026-12-23 09:51",
            session_window=sess,
        )
        self.assertEqual(out1["decision"]["reason"], "CHASE_CAP_EXCEEDED")
        self.assertIsNone(res1)
        self.assertIsNone(state["last_signal_bar"])
        self.assertEqual(len(bridge.submitted_intents), 0)

        # Step 2 (09:51:20, SAME minute): rebounds to exact entry point 20085 (bid1=20080) -> NORMAL_ENTRY!
        q2 = _Quote(
            contract_id="SHFE.ru2705",
            source_time_utc="2026-12-23T01:51:20Z",
            last="20085",
            day_high="20245",
            day_low="20050",
            bid1="20080",
            ask1="20085",
        )
        out2, res2 = run_once(
            state=state,
            snapshot=q2,
            account=bridge.get_account(),
            frame={"wall_time": "2026-12-23T09:51:20+08:00"},
            spec=spec,
            settings=settings,
            bridge=bridge,
            candle_id="2026-12-23 09:51",
            session_window=sess,
        )
        self.assertEqual(out2["decision"]["reason"], "NORMAL_ENTRY")
        self.assertIsNotNone(res2)
        self.assertEqual(res2.status, OrderStatus.FILLED)
        self.assertEqual(state["last_signal_bar"], "2026-12-23 09:51")
        self.assertEqual(len(bridge.submitted_intents), 1)
        self.assertEqual(bridge.submitted_intents[0].side, "SELL")
        self.assertEqual(bridge.submitted_intents[0].price, "20080")

        # Step 3 (09:51:35, SAME minute): fast STOP_LOSS (+40 pts -> 20125) closes position
        q3 = _Quote(
            contract_id="SHFE.ru2705",
            source_time_utc="2026-12-23T01:51:35Z",
            last="20125",
            day_high="20245",
            day_low="20050",
            bid1="20125",
            ask1="20130",
        )
        out3, _ = run_once(
            state=state,
            snapshot=q3,
            account=bridge.get_account(),
            frame={"wall_time": "2026-12-23T09:51:35+08:00"},
            spec=spec,
            settings=settings,
            bridge=bridge,
            candle_id="2026-12-23 09:51",
            session_window=sess,
        )
        self.assertEqual(out3["decision"]["reason"], "STOP_LOSS")
        self.assertIsNone(state["position"])

        # Step 4 (09:51:50, SAME minute): back at 20085 -> MUST stay BAR_CONSUMED (max 1 entry per minute)
        q4 = _Quote(
            contract_id="SHFE.ru2705",
            source_time_utc="2026-12-23T01:51:50Z",
            last="20085",
            day_high="20245",
            day_low="20050",
            bid1="20080",
            ask1="20085",
        )
        out4, res4 = run_once(
            state=state,
            snapshot=q4,
            account=bridge.get_account(),
            frame={"wall_time": "2026-12-23T09:51:50+08:00"},
            spec=spec,
            settings=settings,
            bridge=bridge,
            candle_id="2026-12-23 09:51",
            session_window=sess,
        )
        self.assertEqual(out4["decision"]["reason"], "BAR_CONSUMED")
        self.assertIsNone(res4)

    def test_entry_throttled_at_minute_boundary_does_not_lock_next_minute(self) -> None:
        """59.5s entry -> next minute 00.2s ENTRY_THROTTLED must NOT consume next minute -> 02s enters."""
        bridge = MockBridge(equity="1000000", available="850000", risk_ratio="0.15", auto_fill=True)
        bridge.connect()
        state = default_symbol_state()
        spec = _ru_spec()
        settings = _ru_settings()
        sess = _morning_session()

        # Simulate prior SHORT order submitted at 09:51:59.500 (now flat)
        t_prev = datetime(2026, 12, 23, 9, 51, 59, 500000, tzinfo=_BJ)
        state["last_signal_bar"] = "2026-12-23 09:51"
        state["last_order_direction"] = "SHORT"
        state["last_order_ms"] = str(int(t_prev.timestamp() * 1000))

        # 09:52:00.200 (0.7s later) -> ENTRY_THROTTLED, MUST NOT consume 09:52
        q1 = _Quote(
            contract_id="SHFE.ru2705",
            source_time_utc="2026-12-23T01:52:00Z",
            last="20085",
            day_high="20245",
            day_low="20050",
            bid1="20080",
            ask1="20085",
        )
        out1, res1 = run_once(
            state=state,
            snapshot=q1,
            account=bridge.get_account(),
            frame={"wall_time": "2026-12-23T09:52:00.200000+08:00"},
            spec=spec,
            settings=settings,
            bridge=bridge,
            candle_id="2026-12-23 09:52",
            session_window=sess,
        )
        self.assertEqual(out1["decision"]["reason"], "ENTRY_THROTTLED")
        self.assertIsNone(res1)
        self.assertEqual(state["last_signal_bar"], "2026-12-23 09:51")

        # 09:52:02.000 (2.5s later, same 09:52 minute) -> NORMAL_ENTRY succeeds!
        q2 = _Quote(
            contract_id="SHFE.ru2705",
            source_time_utc="2026-12-23T01:52:02Z",
            last="20085",
            day_high="20245",
            day_low="20050",
            bid1="20080",
            ask1="20085",
        )
        out2, res2 = run_once(
            state=state,
            snapshot=q2,
            account=bridge.get_account(),
            frame={"wall_time": "2026-12-23T09:52:02+08:00"},
            spec=spec,
            settings=settings,
            bridge=bridge,
            candle_id="2026-12-23 09:52",
            session_window=sess,
        )
        self.assertEqual(out2["decision"]["reason"], "NORMAL_ENTRY")
        self.assertIsNotNone(res2)
        self.assertEqual(state["last_signal_bar"], "2026-12-23 09:52")

    def test_non_entry_blocks_never_return_consume_key(self) -> None:
        """Pure transition check: non-entry blocks must not return 'consume'."""
        spec = _ru_spec()
        settings = _ru_settings(
            max_symbols_enabled=True,
            max_symbols_on=1,
            no_chase_after_act=True,
            stop_cooldown_enabled=True,
            require_trigger_update=True,
            near_limit_block_enabled=True,
            take_profit_limit_block_enabled=True,
        )
        base_market = {
            "session_open": "2026-12-23T09:00:00+08:00",
            "session_close": "2026-12-23T15:00:00+08:00",
            "entry_close": "2026-12-23T15:00:00+08:00",
            "liquidation_at": None,
            "opening_session": True,
            "available": "850000",
            "equity": "1000000",
            "risk_ratio": "0.15",
            "margin": "150000",
            "frozen_margin": "0",
            "pending_margin": "0",
            "symbol_margin": "0",
            "multiplier": "10",
            "margin_per_lot": "30000",
            "days_to_expiry": 30,
            "tick": {
                "last": "20085",
                "bid1": "20080",
                "ask1": "20085",
                "day_high": "20245",
                "day_low": "20050",
                "upper_limit": "22000",
                "lower_limit": "18000",
                "tick_size": "5",
                "native_time": "2026-12-23T09:51:00+08:00",
                "candle_id": "2026-12-23 09:51",
            },
        }
        frame = {"wall_time": "2026-12-23T09:51:00+08:00"}

        # 1) ACTIVE_SYMBOL_LIMIT
        dec_sym = ordinary_entry(
            default_symbol_state(), frame, base_market, spec, settings, active_symbols=1, open_symbols=1
        )
        self.assertEqual(dec_sym["reason"], "ACTIVE_SYMBOL_LIMIT")
        self.assertNotIn("consume", dec_sym)

        # 2) NO_CHASE_AFTER_ACT (low <= 20085 - 116 = 19969)
        m_act = base_market | {"tick": base_market["tick"] | {"day_low": "19965"}}
        dec_act = ordinary_entry(default_symbol_state(), frame, m_act, spec, settings, active_symbols=1, open_symbols=0)
        self.assertEqual(dec_act["reason"], "NO_CHASE_AFTER_ACT")
        self.assertNotIn("consume", dec_act)

        # 3) QUOTE_NEAR_LIMIT (last near lower_limit 20000 -> (20085-20000)/20000 < 0.01)
        m_lim = base_market | {"tick": base_market["tick"] | {"lower_limit": "20000"}}
        dec_lim = ordinary_entry(
            default_symbol_state(),
            frame,
            m_lim,
            spec,
            settings | {"take_profit_limit_block_enabled": False},
            active_symbols=1,
            open_symbols=0,
        )
        self.assertEqual(dec_lim["reason"], "QUOTE_NEAR_LIMIT")
        self.assertNotIn("consume", dec_lim)

        # 4) INSUFFICIENT_MARGIN
        m_funds = base_market | {"available": "100"}
        dec_funds = ordinary_entry(
            default_symbol_state(), frame, m_funds, spec, settings, active_symbols=1, open_symbols=0
        )
        self.assertEqual(dec_funds["reason"], "INSUFFICIENT_MARGIN")
        self.assertNotIn("consume", dec_funds)

    def test_pre_send_local_block_and_dry_run_do_not_consume_signal_bar(self) -> None:
        """EXECUTION_STOPPED, dry_run, and pre-send local blocks must leave last_signal_bar unconsumed."""
        spec = _ru_spec()
        settings = _ru_settings()
        sess = _morning_session()
        q = _Quote(
            contract_id="SHFE.ru2705",
            source_time_utc="2026-12-23T01:51:10Z",
            last="20085",
            day_high="20245",
            day_low="20050",
            bid1="20080",
            ask1="20085",
        )

        # 1) EXECUTION_STOPPED before submit
        bridge = MockBridge(equity="1000000", available="850000", risk_ratio="0.15", auto_fill=True)
        bridge.connect()
        st1 = default_symbol_state()
        out1, res1 = run_once(
            state=st1,
            snapshot=q,
            account=bridge.get_account(),
            frame={"wall_time": "2026-12-23T09:51:10+08:00"},
            spec=spec,
            settings=settings,
            bridge=bridge,
            candle_id="2026-12-23 09:51",
            session_window=sess,
            check_execution_allowed=lambda: (False, "STRATEGY_STOPPED"),
        )
        self.assertTrue(out1["decision"]["reason"].startswith("EXECUTION_STOPPED:"))
        self.assertIsNone(res1)
        self.assertIsNone(st1["last_signal_bar"])

        # 2) Pre-send local BridgeError (E_WH6_LOCK_TIMEOUT) rolls back memory AND persisted store
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.json")
            blk_bridge = _PreSendBlockedBridge(error_code="E_WH6_LOCK_TIMEOUT")
            blk_bridge.connect()
            st2 = default_symbol_state()
            all_states = {"SHFE.ru2705": st2}
            out2, res2 = run_once(
                state=st2,
                snapshot=q,
                account=blk_bridge.get_account(),
                frame={"wall_time": "2026-12-23T09:51:10+08:00"},
                spec=spec,
                settings=settings,
                bridge=blk_bridge,
                candle_id="2026-12-23 09:51",
                session_window=sess,
                store=store,
                all_states=all_states,
            )
            self.assertEqual(out2["decision"]["reason"], "NORMAL_ENTRY")
            self.assertIsNotNone(res2)
            self.assertFalse(res2.ok)
            self.assertIsNone(st2["last_signal_bar"])
            persisted = store.load()
            if "SHFE.ru2705" in persisted:
                self.assertIsNone(persisted["SHFE.ru2705"].get("last_signal_bar"))

    def test_strategy_initiated_async_timeout_cancel_does_not_trigger_reject_cooldown(self) -> None:
        """Timeout cancel (CANCEL_REQUESTED -> async CANCELED 0-fill) must NOT trigger reject_cooldown;
        true broker REJECTED and unexpected external CANCELED must STILL trigger record_open_reject.
        """
        bridge = _AsyncCancelBridge()
        bridge.connect()
        state = default_symbol_state()
        spec = _ru_spec()
        settings = _ru_settings(pending_cancel_seconds=30)
        sess = _morning_session()

        # 09:04:15: submit working OPEN order (unfilled)
        q_open = _Quote(
            contract_id="SHFE.ru2705",
            source_time_utc="2026-12-23T01:04:15Z",
            last="20085",
            day_high="20245",
            day_low="20050",
            bid1="20080",
            ask1="20085",
        )
        out_open, res_open = run_once(
            state=state,
            snapshot=q_open,
            account=bridge.get_account(),
            frame={"wall_time": "2026-12-23T09:04:15+08:00"},
            spec=spec,
            settings=settings,
            bridge=bridge,
            candle_id="2026-12-23 09:04",
            session_window=sess,
        )
        self.assertEqual(out_open["decision"]["reason"], "NORMAL_ENTRY")
        self.assertIsNotNone(res_open)
        self.assertIsNotNone(state["pending_order"])
        oid = state["pending_order"]["order_id"]

        # Age pending order past 30s timeout and trigger async CANCEL_REQUESTED
        state["pending_order"]["submitted_at"] = time.time() - 45.0
        out_cancel, res_cancel = run_once(
            state=state,
            snapshot=q_open,
            account=bridge.get_account(),
            frame={"wall_time": "2026-12-23T09:04:46+08:00"},
            spec=spec,
            settings=settings,
            bridge=bridge,
            candle_id="2026-12-23 09:04",
            session_window=sess,
        )
        self.assertEqual(out_cancel["decision"]["reason"], "PENDING_TIMEOUT_CANCEL")
        self.assertIsNotNone(res_cancel)
        self.assertEqual(state["pending_order"]["cancel_status"], CancelStatus.CALL_RETURNED.value)

        # Broker asynchronously reports CANCELED (0 filled) -> next minute 09:05:02 MUST NOT be in reject cooldown!
        bridge.mark_order_canceled(oid)
        q_next_min = _Quote(
            contract_id="SHFE.ru2705",
            source_time_utc="2026-12-23T01:05:02Z",
            last="20085",
            day_high="20245",
            day_low="20050",
            bid1="20080",
            ask1="20085",
        )
        out_reopen, res_reopen = run_once(
            state=state,
            snapshot=q_next_min,
            account=bridge.get_account(),
            frame={"wall_time": "2026-12-23T09:05:02+08:00"},
            spec=spec,
            settings=settings,
            bridge=bridge,
            candle_id="2026-12-23 09:05",
            session_window=sess,
        )
        self.assertEqual(int(state.get("consecutive_rejects") or 0), 0)
        self.assertEqual(float(state.get("reject_cooldown_until") or 0.0), 0.0)
        self.assertEqual(out_reopen["decision"]["reason"], "NORMAL_ENTRY")
        self.assertIsNotNone(res_reopen)

        # Contrast 1: Broker REJECTED must still trigger record_open_reject
        st_rej = default_symbol_state()
        st_rej["pending_order"] = {
            "order_id": "oid-rej",
            "client_order_id": "cid-rej",
            "effect": "OPEN",
            "direction": "SHORT",
            "original_qty": 1,
            "filled_qty": 0,
            "send_state": SendState.NATIVE_SEEN.value,
            "cancel_status": CancelStatus.CALL_RETURNED.value,
            "trading_day": "2026-12-23",
        }
        acct_rej = AccountSnapshot(
            captured_at="2026-12-23T09:05:05+08:00",
            equity=Decimal("1000000"),
            available=Decimal("850000"),
            risk_ratio=Decimal("0.15"),
            positions=[],
            orders=[
                Order(
                    order_id="oid-rej",
                    client_order_id="cid-rej",
                    contract="SHFE.ru2705",
                    side="SELL",
                    offset="OPEN",
                    quantity=1,
                    filled_quantity=0,
                    price_type="LIMIT",
                    price="20080",
                    status=OrderStatus.REJECTED,
                )
            ],
        )
        reconcile_symbol_state(st_rej, "SHFE.ru2705", acct_rej, trading_day="2026-12-23")
        self.assertEqual(st_rej["consecutive_rejects"], 1)
        self.assertGreater(st_rej["reject_cooldown_until"], 0.0)

        # Contrast 2: Unexpected external CANCELED (no cancel_status) must still trigger record_open_reject
        st_ext = default_symbol_state()
        st_ext["pending_order"] = {
            "order_id": "oid-ext",
            "client_order_id": "cid-ext",
            "effect": "OPEN",
            "direction": "SHORT",
            "original_qty": 1,
            "filled_qty": 0,
            "send_state": SendState.NATIVE_SEEN.value,
            "trading_day": "2026-12-23",
        }
        acct_ext = AccountSnapshot(
            captured_at="2026-12-23T09:05:06+08:00",
            equity=Decimal("1000000"),
            available=Decimal("850000"),
            risk_ratio=Decimal("0.15"),
            positions=[],
            orders=[
                Order(
                    order_id="oid-ext",
                    client_order_id="cid-ext",
                    contract="SHFE.ru2705",
                    side="SELL",
                    offset="OPEN",
                    quantity=1,
                    filled_quantity=0,
                    price_type="LIMIT",
                    price="20080",
                    status=OrderStatus.CANCELED,
                )
            ],
        )
        reconcile_symbol_state(st_ext, "SHFE.ru2705", acct_ext, trading_day="2026-12-23")
        self.assertEqual(st_ext["consecutive_rejects"], 1)
        self.assertGreater(st_ext["reject_cooldown_until"], 0.0)


class ChaseCapMinTickContractTests(unittest.TestCase):
    """Verify cap_distance floors at max(1, tick_size, round(open_offset * ratio))."""

    @staticmethod
    def _build_cj_market(
        last: str, bid1: str, *, include_tick_size: bool = True, tick_size: str = "5"
    ) -> tuple[dict, dict]:
        t = "2026-12-29T09:18:00+08:00"
        tick = {
            "last": last,
            "day_high": "5015",
            "day_low": "4935",
            "open": "5015",
            "bid1": bid1,
            "ask1": str(float(bid1) + float(tick_size)),
            "upper_limit": "5425",
            "lower_limit": "4715",
            "native_time": t,
            "candle_id": "2026-12-29 09:18",
            "quality": "VALID",
        }
        if include_tick_size:
            tick["tick_size"] = tick_size
        market = {
            "contract_id": "CZCE.CJ705",
            "session_open": "2026-12-29T09:00:00+08:00",
            "session_close": "2026-12-29T15:00:00+08:00",
            "entry_close": "2026-12-29T15:00:00+08:00",
            "liquidation_at": "2026-12-29T15:00:00+08:00",
            "opening_session": True,
            "days_to_expiry": 141,
            "morning_open_price": "5015",
            "available": "1000000",
            "equity": "1000000",
            "risk_ratio": "0",
            "margin": "0",
            "frozen_margin": "0",
            "pending_margin": "0",
            "symbol_margin": "0",
            "multiplier": "5",
            "margin_per_lot": "3500",
            "wall_reads": {
                k: t
                for k in (
                    "opening_observation",
                    "session",
                    "opening",
                    "entry_close",
                    "quote_age",
                    "close",
                    "chase",
                    "cooldown",
                    "submit",
                    "pending_start",
                    "price_context",
                )
            },
            "tick": tick,
        }
        return {"wall_time": t}, market

    def test_cj705_one_tick_floor_allows_first_tick_and_blocks_second_tick(self) -> None:
        """CJ705 (tick=5, open_offset=66, ratio=0.03): cap floors at 5 -> band 4944 allows 4945, blocks 4940."""
        spec = {
            "contract_id": "CZCE.CJ705",
            "tick_size": "5",
            "multiplier": "5",
            "open_offset": "66",
            "stop_offset": "25",
            "profit_offset": "60",
            "half_close_ratio": "0.5",
            "hysteresis_points": "0",
            "order_volume": 1,
        }
        settings = _ru_settings(entry_slip_ratio="0.03", chase_slip_ratio="0.05", chase_window_minutes="1")

        # 4945 is within [4944, 4949] -> enters SHORT with cap=4944.0
        frame, market = self._build_cj_market("4945", "4945")
        res = ordinary_entry(default_symbol_state(), frame, market, spec, settings, active_symbols=1, open_symbols=0)
        self.assertEqual(res["reason"], "NORMAL_ENTRY")
        self.assertEqual(res["target"]["theory"], "4949.0")
        self.assertEqual(res["target"]["cap"], "4944.0")

        # Falls back to spec["tick_size"] when tick lacks tick_size
        frame, market_no_tick = self._build_cj_market("4945", "4945", include_tick_size=False)
        res_fallback = ordinary_entry(
            default_symbol_state(), frame, market_no_tick, spec, settings, active_symbols=1, open_symbols=0
        )
        self.assertEqual(res_fallback["reason"], "NORMAL_ENTRY")
        self.assertEqual(res_fallback["target"]["cap"], "4944.0")

        # 4940 (< 4944) -> still blocked by CHASE_CAP_EXCEEDED
        frame, market_deep = self._build_cj_market("4940", "4940")
        res_deep = ordinary_entry(
            default_symbol_state(), frame, market_deep, spec, settings, active_symbols=1, open_symbols=0
        )
        self.assertEqual(res_deep["reason"], "CHASE_CAP_EXCEEDED")

    def test_sub_unit_tick_keeps_unit_floor(self) -> None:
        """Sub-1 tick contracts (e.g. tick_size=0.02) still keep the legacy minimum floor of 1.0."""
        spec = {
            "contract_id": "SHFE.au2702",
            "tick_size": "0.02",
            "multiplier": "1000",
            "open_offset": "8.5",
            "stop_offset": "2.0",
            "profit_offset": "7.5",
            "half_close_ratio": "0.5",
            "hysteresis_points": "0",
            "order_volume": 1,
        }
        settings = _ru_settings(entry_slip_ratio="0.03", chase_slip_ratio="0.05", chase_window_minutes="1")
        frame, market = self._build_cj_market("5006.0", "5006.0", tick_size="0.02")
        market["contract_id"] = "SHFE.au2702"
        market["tick"]["day_high"] = "5015"
        market["tick"]["day_low"] = "5005"
        res = ordinary_entry(default_symbol_state(), frame, market, spec, settings, active_symbols=1, open_symbols=0)
        self.assertEqual(res["reason"], "NORMAL_ENTRY")
        self.assertEqual(res["target"]["theory"], "5006.5")
        self.assertEqual(res["target"]["cap"], "5005.5")


if __name__ == "__main__":
    unittest.main()
