"""Regression tests for v0.5.0 Batch 5A (S04 §4): B0/B1/B2 final authorization timing & quote-age checks."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest

from bridges.mock import MockBridge
from contracts import ExecutionResult, OrderIntent, OrderStatus
from strategy_core.market.market_data import MarketQuoteSnapshot
from strategy_core.runtime import default_symbol_spec, default_trade_settings, run_once
from strategy_core.state import StateStore, default_symbol_state

_BJ = timezone(timedelta(hours=8))
_CID = "SHFE.ao2702"


def _make_ao_spec() -> dict:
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


def _make_ao_quote(
    dt: datetime, *, last: str = "2657", high: str = "2677", low: str = "2655", open_px: str = "2675"
) -> MarketQuoteSnapshot:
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
        last=last,
        day_high=high,
        day_low=low,
        bid1=last,
        ask1=last,
        tick_size="1",
        lower_limit="2400",
        upper_limit="2900",
        open=open_px,
    )


class _GateAwareMockBridge(MockBridge):
    """MockBridge subclass that invokes check_execution_allowed & before_send_boundary like WH6Bridge."""

    def __init__(self, *, on_before_gate=None) -> None:
        super().__init__(auto_fill=True, equity=Decimal("1000000"), available=Decimal("850000"))
        self.on_before_gate = on_before_gate
        self.real_submit_calls = 0
        self.last_gate_denial: str | None = None

    def submit_order(
        self,
        intent: OrderIntent,
        *,
        before_send_boundary=None,
        check_execution_allowed=None,
    ) -> ExecutionResult:
        if self.on_before_gate is not None:
            self.on_before_gate()
        if check_execution_allowed is not None:
            allowed, deny_reason = check_execution_allowed()
            if not allowed:
                self.last_gate_denial = deny_reason
                return ExecutionResult(
                    ok=False,
                    status=OrderStatus.REJECTED,
                    reason=f"INTENT_EXPIRED:{deny_reason}",
                    contract=intent.contract,
                    client_order_id=intent.client_order_id,
                    raw_details={"definitely_not_sent": True, "send_possible": False, "error_code": "E_INTENT_EXPIRED"},
                )
        if before_send_boundary is not None:
            before_send_boundary({"known_ids": [], "unassigned_counts": {}})
        self.real_submit_calls += 1
        return super().submit_order(intent)


class TestBatch5AEntryTimingGate(unittest.TestCase):
    def _run_entry_case(
        self,
        *,
        decision_dt: datetime,
        gate_dt: datetime | None = None,
        settings_overrides: dict | None = None,
    ) -> tuple[dict, dict, ExecutionResult | None, _GateAwareMockBridge]:
        clock_now = [decision_dt]

        def _advance_clock() -> None:
            if gate_dt is not None:
                clock_now[0] = gate_dt

        bridge = _GateAwareMockBridge(on_before_gate=_advance_clock)
        bridge.connect()
        state = default_symbol_state()
        spec = _make_ao_spec()
        settings = default_trade_settings() | {
            "no_open_before_close_minutes": "10",
            "max_quote_age_seconds": "0",
        }
        if settings_overrides:
            settings.update(settings_overrides)
        snap = _make_ao_quote(decision_dt)
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.json")
            all_states = {_CID: state}
            outcome, res = run_once(
                state=state,
                snapshot=snap,
                account=bridge.get_account(),
                frame={"wall_time": decision_dt.isoformat()},
                spec=spec,
                settings=settings,
                bridge=bridge,
                multiplier="20",
                contract_id=_CID,
                store=store,
                all_states=all_states,
                clock=lambda: clock_now[0],
            )
        return state, outcome, res, bridge

    def test_b0_baseline_immediate_open_direct_window_block_and_session_closed_delay(self) -> None:
        # 1) 14:49:59 immediate send -> 1 open order
        t_ok = datetime(2026, 12, 23, 14, 49, 59, tzinfo=_BJ)
        _st1, _out1, res1, br1 = self._run_entry_case(decision_dt=t_ok, gate_dt=t_ok)
        self.assertEqual(br1.real_submit_calls, 1)
        self.assertIsNotNone(res1)
        assert res1 is not None
        self.assertTrue(res1.ok)

        # 2) 14:50:01 decision directly inside 10-min no-open window -> 0 open orders
        t_win = datetime(2026, 12, 23, 14, 50, 1, tzinfo=_BJ)
        _st2, out2, res2, br2 = self._run_entry_case(decision_dt=t_win, gate_dt=t_win)
        self.assertEqual(br2.real_submit_calls, 0)
        self.assertIsNone(res2)
        self.assertEqual(out2["decision"]["reason"], "CLOSE_ENTRY_WINDOW")

        # 3) 14:49:59 decision, delayed until 15:00:01 at gate -> 0 open orders (SESSION_CLOSED)
        t_closed = datetime(2026, 12, 23, 15, 0, 1, tzinfo=_BJ)
        st3, _out3, _res3, br3 = self._run_entry_case(decision_dt=t_ok, gate_dt=t_closed)
        self.assertEqual(br3.real_submit_calls, 0)
        self.assertIn(br3.last_gate_denial, {"TRADING_BREAK", "SESSION_CLOSED"})
        self.assertIsNone(st3.get("pending_order"))

    def test_b1_queued_entry_crossing_into_close_entry_window_is_blocked_without_side_effects(self) -> None:
        t_dec = datetime(2026, 12, 23, 14, 49, 59, tzinfo=_BJ)
        t_gate = datetime(2026, 12, 23, 14, 50, 1, tzinfo=_BJ)
        st, _out, res, br = self._run_entry_case(decision_dt=t_dec, gate_dt=t_gate)

        self.assertEqual(br.real_submit_calls, 0, "Queued OPEN crossing 14:50:00 must be blocked at final gate")
        self.assertEqual(br.last_gate_denial, "CLOSE_ENTRY_WINDOW")
        self.assertIsNotNone(res)
        assert res is not None
        self.assertFalse(res.ok)
        self.assertIsNone(st.get("pending_order"))
        self.assertEqual(st.get("target_count"), 0)
        self.assertIsNone(st.get("last_signal_bar"))
        self.assertEqual(st.get("daily_orders_count"), 0)
        self.assertFalse(st.get("day_stop"))

    def test_b2_queued_entry_with_stale_quote_age_blocked_and_controls_pass(self) -> None:
        t_dec = datetime(2026, 12, 23, 10, 1, 0, tzinfo=_BJ)

        # 1) max_quote_age_seconds=2, delayed 6s -> blocked with QUOTE_AGE and zero side effects
        st_stale, _out_s, _res_s, br_stale = self._run_entry_case(
            decision_dt=t_dec,
            gate_dt=t_dec + timedelta(seconds=6),
            settings_overrides={"max_quote_age_seconds": "2"},
        )
        self.assertEqual(br_stale.real_submit_calls, 0)
        self.assertEqual(br_stale.last_gate_denial, "QUOTE_AGE")
        self.assertIsNone(st_stale.get("pending_order"))
        self.assertEqual(st_stale.get("target_count"), 0)
        self.assertIsNone(st_stale.get("last_signal_bar"))
        self.assertEqual(st_stale.get("daily_orders_count"), 0)

        # 2) Control: max_quote_age_seconds=0 (disabled), delayed 6s -> allowed
        _st_off, _out_o, res_off, br_off = self._run_entry_case(
            decision_dt=t_dec,
            gate_dt=t_dec + timedelta(seconds=6),
            settings_overrides={"max_quote_age_seconds": "0"},
        )
        self.assertEqual(br_off.real_submit_calls, 1)
        assert res_off is not None
        self.assertTrue(res_off.ok)

        # 3) Control: max_quote_age_seconds=2, delayed 1s (fresh) -> allowed
        _st_ok, _out_f, res_ok, br_ok = self._run_entry_case(
            decision_dt=t_dec,
            gate_dt=t_dec + timedelta(seconds=1),
            settings_overrides={"max_quote_age_seconds": "2"},
        )
        self.assertEqual(br_ok.real_submit_calls, 1)
        assert res_ok is not None
        self.assertTrue(res_ok.ok)

    def test_protective_close_allowed_in_close_entry_window_and_user_stop_blocks_all(self) -> None:
        # Holding 1 SHORT at 2657, price jumps to 2675 (stop loss) at 14:52:00 (inside close entry window)
        t_prot = datetime(2026, 12, 23, 14, 52, 0, tzinfo=_BJ)
        clock_now = [t_prot]
        bridge = _GateAwareMockBridge(on_before_gate=lambda: clock_now.__setitem__(0, t_prot + timedelta(seconds=6)))
        bridge.connect()
        bridge.seed_position(_CID, "SHORT", today_qty=1, yesterday_qty=0, avg_price=Decimal("2657"))

        state = default_symbol_state()
        state["trading_day"] = "2026-12-23"
        state["position"] = {
            "direction": "SHORT",
            "actual_qty": 1,
            "target_max_qty": 1,
            "theory": "2657",
            "stop": "15",
            "profit": "40",
            "peak": "0",
            "protected": False,
            "half_stage": 0,
            "exit_target": None,
        }
        spec = _make_ao_spec()
        settings = default_trade_settings() | {
            "no_open_before_close_minutes": "10",
            "max_quote_age_seconds": "2",
        }
        snap = _make_ao_quote(t_prot, last="2675", high="2677", low="2655", open_px="2675")
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.json")
            _out, res = run_once(
                state=state,
                snapshot=snap,
                account=bridge.get_account(),
                frame={"wall_time": t_prot.isoformat()},
                spec=spec,
                settings=settings,
                bridge=bridge,
                multiplier="20",
                contract_id=_CID,
                store=store,
                all_states={_CID: state},
                clock=lambda: clock_now[0],
            )
        self.assertEqual(
            bridge.real_submit_calls, 1, "Protective stop-loss close must NOT be blocked by entry-only gates"
        )
        assert res is not None
        self.assertTrue(res.ok)

        # User-stopped authorization still blocks protective close
        bridge2 = _GateAwareMockBridge()
        bridge2.connect()
        bridge2.seed_position(_CID, "SHORT", today_qty=1, yesterday_qty=0, avg_price=Decimal("2657"))
        state2 = default_symbol_state()
        state2["trading_day"] = "2026-12-23"
        state2["position"] = dict(
            state["position"]
            or {
                "direction": "SHORT",
                "actual_qty": 1,
                "target_max_qty": 1,
                "theory": "2657",
                "stop": "15",
                "profit": "40",
                "peak": "0",
                "protected": False,
                "half_stage": 0,
                "exit_target": None,
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            store2 = StateStore(Path(tmp) / "state.json")
            _out2, res2 = run_once(
                state=state2,
                snapshot=snap,
                account=bridge2.get_account(),
                frame={"wall_time": t_prot.isoformat()},
                spec=spec,
                settings=settings,
                bridge=bridge2,
                multiplier="20",
                contract_id=_CID,
                store=store2,
                all_states={_CID: state2},
                clock=lambda: t_prot,
                check_execution_allowed=lambda: (False, "USER_STOPPED"),
            )
        self.assertEqual(bridge2.real_submit_calls, 0)
        self.assertIsNone(res2)


if __name__ == "__main__":
    unittest.main()
