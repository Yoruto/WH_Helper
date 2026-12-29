"""Regression tests for exchange minimum opening lot floors and runtime auto-learning."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import unittest

from bridges.mock import MockBridge
from contracts import ExecutionResult, OrderIntent, OrderStatus
from contracts.instruments import (
    get_min_open_volume,
    parse_min_open_volume_reject,
    validate_symbol_min_open_volume,
)
from strategy_core.dsv.transition import ordinary_entry
from strategy_core.runtime import run_once
from strategy_core.runtime.config_diagnostics import diagnose_config_combinations
from strategy_core.runtime.context_helpers import _roll_day_if_needed, default_trade_settings
from strategy_core.scheduling import SessionWindow
from strategy_core.state import default_symbol_state
from strategy_core.state.reconcile import MAX_LEARNED_MIN_OPEN_VOLUME, maybe_learn_min_open_volume


@dataclass(frozen=True)
class _Quote:
    contract_id: str
    source_time_utc: str
    last: str
    day_high: str
    day_low: str
    bid1: str
    ask1: str
    tick_size: str = "1"
    lower_limit: str = "7000"
    upper_limit: str = "9500"
    open: str = "8200"


class _MinLotRejectBridge(MockBridge):
    """Rejects OPEN orders below ``required_min_open`` with WH6's exact reject wording."""

    def __init__(self, required_min_open: int, *, reason_text: str = "REJECTED:废单:委托数量超过允许委托下限") -> None:
        super().__init__(equity="1000000", available="850000", risk_ratio="0.10", auto_fill=True)
        self.required_min_open = required_min_open
        self.reason_text = reason_text
        self.attempted_qtys: list[int] = []

    def submit_order(
        self,
        intent: OrderIntent,
        *,
        before_send_boundary=None,
        check_execution_allowed=None,
    ) -> ExecutionResult:
        if intent.offset == "OPEN":
            self.attempted_qtys.append(intent.quantity)
            if intent.quantity < self.required_min_open:
                if before_send_boundary is not None:
                    before_send_boundary({})
                return ExecutionResult(
                    ok=False,
                    status=OrderStatus.REJECTED,
                    reason=self.reason_text,
                    client_order_id=intent.client_order_id,
                    contract=intent.contract,
                    raw_details={
                        "boundary_crossed": True,
                        "reconciled_status": self.reason_text,
                    },
                )
        return super().submit_order(
            intent,
            before_send_boundary=before_send_boundary,
            check_execution_allowed=check_execution_allowed,
        )


def _morning_session() -> SessionWindow:
    return SessionWindow(
        trading_day="2026-12-29",
        session_open="2026-12-29T09:00:00+08:00",
        session_close="2026-12-29T15:00:00+08:00",
        is_opening_session=True,
        force_close_at_end=False,
    )


class MinOpenVolumeTests(unittest.TestCase):
    def test_gfex_lc_and_ps_static_min_open_volumes(self) -> None:
        self.assertEqual(get_min_open_volume("GFEX.ps2704"), 5)
        self.assertEqual(get_min_open_volume("GFEX.lc2705"), 2)
        self.assertEqual(get_min_open_volume("DCE.m2705"), 1)

        warn = validate_symbol_min_open_volume({"contract_id": "GFEX.lc2705", "order_volume": 1})
        self.assertIsNotNone(warn)
        assert warn is not None
        self.assertEqual(warn["min_open_volume"], 2)
        self.assertEqual(warn["configured"], 1)

        diags = diagnose_config_combinations(
            symbols=[{"contract_id": "GFEX.lc2705", "enabled": True, "order_volume": 1}],
            trade={},
        )
        codes = {d["code"] for d in diags}
        self.assertIn("ORDER_VOLUME_BELOW_EXCHANGE_MIN", codes)

    def test_gfex_lc2705_fixed_one_lot_lifts_to_two_lots(self) -> None:
        spec = {
            "contract_id": "GFEX.lc2705",
            "tick_size": "20",
            "multiplier": "1",
            "open_offset": "1490",
            "stop_offset": "360",
            "profit_offset": "1340",
            "half_close_ratio": "0.5",
            "hysteresis_points": "0",
            "order_volume": 1,
        }
        settings = default_trade_settings() | {"morning_open_gap_block_enabled": False}
        t = "2026-12-29T13:49:00+08:00"
        market = {
            "contract_id": "GFEX.lc2705",
            "session_open": "2026-12-29T09:00:00+08:00",
            "session_close": "2026-12-29T15:00:00+08:00",
            "entry_close": "2026-12-29T15:00:00+08:00",
            "liquidation_at": "2026-12-29T15:00:00+08:00",
            "opening_session": True,
            "days_to_expiry": 141,
            "available": "500000",
            "equity": "500000",
            "risk_ratio": "0.1",
            "margin": "50000",
            "frozen_margin": "0",
            "pending_margin": "0",
            "symbol_margin": "0",
            "multiplier": "1",
            "margin_per_lot": "15000",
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
            "tick": {
                "last": "101500",
                "day_high": "101500",
                "day_low": "100000",
                "open": "100100",
                "bid1": "101480",
                "ask1": "101500",
                "upper_limit": "110000",
                "lower_limit": "90000",
                "tick_size": "20",
                "native_time": t,
                "candle_id": "2026-12-29 13:49",
                "quality": "VALID",
            },
        }
        res = ordinary_entry(
            default_symbol_state(),
            {"wall_time": t},
            market,
            spec,
            settings,
            active_symbols=1,
            open_symbols=0,
        )
        self.assertEqual(res["reason"], "NORMAL_ENTRY")
        self.assertEqual(res["target"]["quantity"], 2)

    def test_parse_min_open_volume_reject_variants(self) -> None:
        self.assertEqual(parse_min_open_volume_reject("REJECTED:废单:委托数量超过允许委托下限"), (True, None))
        self.assertEqual(parse_min_open_volume_reject("最小开仓下单数量为5手"), (True, 5))
        self.assertEqual(parse_min_open_volume_reject("开仓数量不得低于4手"), (True, 4))
        self.assertEqual(parse_min_open_volume_reject("REJECTED:废单:资金不足"), (False, None))
        self.assertEqual(parse_min_open_volume_reject(None), (False, None))

    def test_runtime_auto_learns_min_open_qty_and_succeeds_for_unlisted_contract(self) -> None:
        """Any unlisted contract rejecting with '委托数量超过允许委托下限' steps up 1 -> 2 -> 3 and fills."""
        bridge = _MinLotRejectBridge(required_min_open=3)
        bridge.connect()
        state = default_symbol_state()
        spec = {
            "contract_id": "DCE.eb2705",
            "tick_size": "1",
            "multiplier": "5",
            "open_offset": "100",
            "stop_offset": "30",
            "profit_offset": "90",
            "half_close_ratio": "0.5",
            "hysteresis_points": "0",
            "order_volume": 1,
            "margin_per_lot": "5000",
        }
        settings = default_trade_settings() | {
            "morning_open_gap_block_enabled": False,
            "first_minute_hysteresis_enabled": False,
            "first_minute_jump_block_enabled": False,
            "block_trading_breaks": False,
        }
        sess = _morning_session()

        for minute, expected_qty, expected_status in (
            ("10:01", 1, OrderStatus.REJECTED),
            ("10:02", 2, OrderStatus.REJECTED),
            ("10:03", 3, OrderStatus.FILLED),
        ):
            q = _Quote(
                contract_id="DCE.eb2705",
                source_time_utc=f"2026-12-29T02:{minute.split(':')[1]}:10Z",
                last="8200",
                day_high="8300",
                day_low="8150",
                bid1="8200",
                ask1="8201",
            )
            _out, res = run_once(
                state=state,
                snapshot=q,
                account=bridge.get_account(),
                frame={"wall_time": f"2026-12-29T{minute}:10+08:00"},
                spec=spec,
                settings=settings,
                bridge=bridge,
                candle_id=f"2026-12-29 {minute}",
                session_window=sess,
            )
            self.assertIsNotNone(res)
            assert res is not None
            self.assertEqual(res.status, expected_status)
            self.assertEqual(bridge.attempted_qtys[-1], expected_qty)
            self.assertFalse(state["day_stop"])
            self.assertEqual(state.get("consecutive_rejects", 0), 0)

        self.assertEqual(bridge.attempted_qtys, [1, 2, 3])
        self.assertEqual(state["learned_min_open_qty"], 3)
        self.assertIsNotNone(state["position"])
        self.assertEqual(state["position"]["actual_qty"], 3)

    def test_learned_min_open_qty_caps_and_resets_on_new_day(self) -> None:
        st = default_symbol_state()
        st["trading_day"] = "2026-12-29"
        # Explicit qty jumps directly
        self.assertEqual(
            maybe_learn_min_open_volume(st, attempted_qty=1, reason="最小开仓下单数量为5手"),
            5,
        )
        self.assertEqual(st["learned_min_open_qty"], 5)

        # Blind stepping stops at MAX_LEARNED_MIN_OPEN_VOLUME
        st2 = default_symbol_state()
        self.assertIsNone(
            maybe_learn_min_open_volume(
                st2,
                attempted_qty=MAX_LEARNED_MIN_OPEN_VOLUME,
                reason="REJECTED:废单:委托数量超过允许委托下限",
            )
        )
        self.assertIsNone(st2["learned_min_open_qty"])

        # Day rollover clears learned_min_open_qty so lowered exchange minimums re-adapt
        _roll_day_if_needed(st, "2026-12-30", allow_reset=True, is_live_roll=True)
        self.assertIsNone(st["learned_min_open_qty"])


if __name__ == "__main__":
    unittest.main()
