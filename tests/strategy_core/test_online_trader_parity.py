"""Parity and deterministic replay tests aligning Strategy Core with OnlineTrader."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from bridges.mock import MockBridge
from contracts import OrderIntent, OrderStatus
from strategy_core.market.market_data import normalize_ctp_depth
from strategy_core.runtime import run_once
from strategy_core.scheduling import in_scheduled_close_window, resolve_session_window
from strategy_core.state import default_symbol_state, record_fill_from_order

_BJ = timezone(timedelta(hours=8))


def _make_snap(
    contract_id: str,
    last: float,
    bid1: float,
    ask1: float,
    tick_size: str = "5",
    *,
    update_time: str = "14:59:50",
):
    symbol = contract_id.split(".")[-1]
    exchange = contract_id.split(".")[0]
    return normalize_ctp_depth(
        {
            "InstrumentID": symbol,
            "ExchangeID": exchange,
            "ActionDay": "20261215",
            "TradingDay": "20261215",
            "UpdateTime": update_time,
            "UpdateMillisec": 0,
            "LastPrice": last,
            "BidPrice1": bid1,
            "AskPrice1": ask1,
            "HighestPrice": last + 50.0,
            "LowestPrice": last - 50.0,
            "UpperLimitPrice": last + 500.0,
            "LowerLimitPrice": last - 500.0,
        },
        contract_id=contract_id,
        source_epoch=1,
        recv_seq=1,
        received_mono_ns=time.monotonic_ns(),
        tick_size=tick_size,
    )


class OnlineTraderParityTests(unittest.TestCase):
    def setUp(self) -> None:
        from contracts import load_app_config

        cfg_path = Path(__file__).resolve().parents[2] / "config" / "runtime.json"
        self.cfg = load_app_config(cfg_path).config

    def test_shfe_split_close_today_and_historical_via_close_routes(self) -> None:
        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        bridge.seed_position("SHFE.ru2701", "LONG", today_qty=1, yesterday_qty=1)

        st = default_symbol_state()
        st["position_cycle_id"] = "cyc-shfe-1"
        record_fill_from_order(
            st,
            contract_id="SHFE.ru2701",
            direction="LONG",
            effect="OPEN",
            offset_kind="OPEN",
            quantity=1,
            trading_day="2026-12-14",
            trade_key="t-hist",
            position_cycle_id="cyc-shfe-1",
        )
        record_fill_from_order(
            st,
            contract_id="SHFE.ru2701",
            direction="LONG",
            effect="OPEN",
            offset_kind="OPEN",
            quantity=1,
            trading_day="2026-12-15",
            trade_key="t-today",
            position_cycle_id="cyc-shfe-1",
        )
        st["position"] = {
            "direction": "LONG",
            "owned": 2,
            "theory": "17000",
            "stop": "40",
            "profit": "110",
            "peak": "0",
            "protected": False,
            "half_stage": 0,
            "exit_target": None,
        }

        # Price triggers stop loss (< 17000 - 40)
        snap = _make_snap("SHFE.ru2701", 16950.0, 16945.0, 16950.0, tick_size="5", update_time="10:15:00")
        spec = {"contract_id": "SHFE.ru2701", "tick_size": "5", "multiplier": "10", "half_close_ratio": "0.4"}
        out, res = run_once(
            state=st,
            snapshot=snap,
            account=bridge.get_account(),
            frame={"wall_time": "2026-12-15T10:15:00+08:00"},
            spec=spec,
            settings=self.cfg["trade"],
            bridge=bridge,
        )
        self.assertIsNotNone(res)
        intents = out.get("intents", [])
        self.assertEqual(len(intents), 2)
        offsets_and_qtys = {(i.offset, i.quantity) for i in intents}
        self.assertEqual(offsets_and_qtys, {("CLOSE_TODAY", 1), ("CLOSE", 1)})
        self.assertEqual(bridge.get_positions(), [])

    def test_session_window_and_scheduled_close(self) -> None:
        cffex_day = resolve_session_window("CFFEX.IF2612", datetime(2026, 12, 15, 14, 59, 50, tzinfo=_BJ))
        self.assertTrue(cffex_day.session_open.endswith("09:30:00+08:00"))
        self.assertTrue(
            in_scheduled_close_window(
                cffex_day, datetime(2026, 12, 15, 14, 59, 50, tzinfo=_BJ), close_before_seconds=20
            )
        )

        shfe_night = resolve_session_window("SHFE.ru2701", datetime(2026, 12, 15, 21, 5, 0, tzinfo=_BJ))
        self.assertEqual(shfe_night.trading_day, "2026-12-16")
        self.assertTrue(shfe_night.force_close_at_end)
        self.assertTrue(
            in_scheduled_close_window(
                shfe_night, datetime(2026, 12, 15, 22, 59, 0, tzinfo=_BJ), close_before_seconds=90
            )
        )
        self.assertFalse(
            in_scheduled_close_window(
                shfe_night, datetime(2026, 12, 15, 22, 58, 0, tzinfo=_BJ), close_before_seconds=90
            )
        )
        ao_night = resolve_session_window("SHFE.ao2702", datetime(2026, 12, 16, 0, 59, 0, tzinfo=_BJ))
        self.assertTrue(ao_night.force_close_at_end)
        self.assertTrue(
            in_scheduled_close_window(ao_night, datetime(2026, 12, 16, 0, 59, 0, tzinfo=_BJ), close_before_seconds=90)
        )
        ag_night = resolve_session_window("SHFE.ag2702", datetime(2026, 12, 16, 2, 29, 0, tzinfo=_BJ))
        self.assertTrue(ag_night.force_close_at_end)
        self.assertTrue(
            in_scheduled_close_window(ag_night, datetime(2026, 12, 16, 2, 29, 0, tzinfo=_BJ), close_before_seconds=90)
        )

        night_bridge = MockBridge(auto_fill=True)
        night_bridge.connect()
        night_bridge.seed_position("SHFE.ru2705", "LONG", today_qty=1)
        night_st = default_symbol_state()
        night_st["night_reference"] = {
            "trading_day": "2026-12-16",
            "native_time": "2026-12-15T22:55:00+08:00",
            "high": "20100",
            "low": "19900",
            "last": "20020",
            "complete": False,
        }
        night_st["position"] = {
            "direction": "LONG",
            "actual_qty": 1,
            "target_max_qty": 1,
            "theory": "20000.0",
            "stop": "40.0",
            "profit": "145.0",
            "peak": "0",
            "protected": False,
            "half_stage": 0,
            "exit_target": None,
        }
        night_snap = _make_snap("SHFE.ru2705", 20020.0, 20015.0, 20020.0, tick_size="5")
        night_out, night_res = run_once(
            state=night_st,
            snapshot=night_snap,
            account=night_bridge.get_account(),
            frame={"wall_time": "2026-12-15T22:59:00+08:00"},
            spec={"contract_id": "SHFE.ru2705", "tick_size": "5", "multiplier": "10"},
            settings=self.cfg["trade"],
            bridge=night_bridge,
            session_window=shfe_night,
        )
        self.assertEqual(night_out["decision"]["reason"], "SCHEDULED_CLOSE")
        self.assertEqual(night_st["night_reference"]["fallback"], "LONG")
        self.assertIsNotNone(night_res)
        assert night_res is not None
        self.assertEqual(night_res.status, OrderStatus.FILLED)
        self.assertEqual(night_bridge.get_positions(), [])

        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        bridge.seed_position("CFFEX.IF2612", "LONG", today_qty=1)
        st = default_symbol_state()
        st["position"] = {
            "direction": "LONG",
            "owned": 1,
            "theory": "3980.0",
            "stop": "10.0",
            "profit": "30.0",
            "peak": "0",
            "protected": False,
            "half_stage": 0,
            "exit_target": None,
        }
        snap = _make_snap("CFFEX.IF2612", 3985.0, 3984.8, 3985.2, tick_size="0.2")
        out, res = run_once(
            state=st,
            snapshot=snap,
            account=bridge.get_account(),
            frame={"wall_time": "2026-12-15T14:59:50+08:00"},
            spec={"contract_id": "CFFEX.IF2612", "tick_size": "0.2", "multiplier": "300"},
            settings=self.cfg["trade"],
            bridge=bridge,
            session_window=cffex_day,
        )
        self.assertEqual(out["decision"]["reason"], "SCHEDULED_CLOSE")
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res.status, OrderStatus.FILLED)
        self.assertEqual(bridge.get_positions(), [])

    def test_unknown_send_blocks_duplicate_and_daily_limit(self) -> None:
        bridge = MockBridge(auto_fill=False)
        bridge.connect()
        st = default_symbol_state()
        st["pending_order"] = {
            "child_order_id": "cid-unk",
            "client_order_id": "cid-unk",
            "order_id": None,
            "native_id": None,
            "contract_id": "CFFEX.IF2612",
            "original_qty": 1,
            "filled_qty": 0,
            "send_state": "UNKNOWN",
            "broker_state": "NOT_SEEN",
            "terminal_confirmed": False,
            "submitted_at": time.time(),
            "trading_day": "2026-12-15",
        }
        snap = _make_snap("CFFEX.IF2612", 3985.0, 3984.8, 3985.2, tick_size="0.2")
        out, res = run_once(
            state=st,
            snapshot=snap,
            account=bridge.get_account(),
            frame={"wall_time": "2026-12-15T10:00:00+08:00"},
            spec={"contract_id": "CFFEX.IF2612", "tick_size": "0.2", "multiplier": "300"},
            settings=self.cfg["trade"],
            bridge=bridge,
        )
        self.assertEqual(out["decision"]["reason"], "PENDING_ORDER_ACTIVE")
        self.assertTrue(out["decision"]["send_uncertain"])
        self.assertIsNone(res)

        st2 = default_symbol_state()
        st2["daily_orders_date"] = "2026-12-15"
        st2["daily_orders_count"] = 200
        out2, res2 = run_once(
            state=st2,
            snapshot=snap,
            account=bridge.get_account(),
            frame={"wall_time": "2026-12-15T10:00:00+08:00"},
            spec={"contract_id": "CFFEX.IF2612", "tick_size": "0.2", "multiplier": "300"},
            settings=self.cfg["trade"],
            bridge=bridge,
        )
        self.assertEqual(out2["decision"]["reason"], "DAILY_ORDER_LIMIT_REACHED")
        self.assertIsNone(res2)

    def test_daily_loss_and_protection_stops_aligned_with_online_trader(self) -> None:
        from decimal import Decimal
        from strategy_core.dsv.business_statistics import (
            NET_LOSS_REASON,
            STREAK_LOSS_REASON,
            reduce_stops,
        )
        from strategy_core.dsv.transition import ordinary_entry
        from strategy_core.runtime.context_helpers import default_trade_settings
        from strategy_core.runtime.order_dispatch import _apply_protect_event_side_effects

        trade_cfg = self.cfg["trade"]
        eff_cfg = default_trade_settings() | trade_cfg
        for key, expected in {
            "max_net_loss_stops": 2,
            "consecutive_loss_stop_enabled": True,
            "max_consecutive_loss_stops": 2,
            "month_stop_days": 4,
            "protect_stop_day": True,
            "stop_day_on_trailing": True,
            "stop_day_on_profit": True,
            "no_chase_after_act": True,
            "no_open_after_open": False,
            "geometry_filter_enabled": True,
            "first_minute_jump_block_enabled": True,
            "first_minute_hysteresis_enabled": True,
            "morning_open_gap_block_enabled": True,
            "near_limit_block_enabled": True,
            "take_profit_limit_block_enabled": True,
            "close_before_seconds": 90,
            "entry_slip_ratio": "0.03",
            "chase_slip_ratio": "0.05",
            "max_symbols_on": 4,
            "continuation_entry": True,
            "cont_stop_day_stop": True,
            "continuation_ignore_no_open": False,
        }.items():
            self.assertEqual(trade_cfg.get(key), expected, f"mismatch for {key}")

        # 1) Consecutive-loss daily stop triggers even when net loss multiple is 0
        streak_res = reduce_stops(
            "SHFE.ru2705",
            "2026-12-22",
            loss=Decimal("20"),
            stop_streak=2,
            continuation_stopped=False,
            day_stopped=False,
            day_stopped_reason=None,
            history=[],
            month_stop=None,
            calendar=["2026-12-22"],
            stop_offset="40",
            trade=eff_cfg | {"max_net_loss_stops": 0},
        )
        self.assertTrue(streak_res["state"]["day_stopped"])
        self.assertEqual(streak_res["state"]["day_stopped_reason"], STREAK_LOSS_REASON.format(count=2))
        self.assertIn("CONSECUTIVE_LOSS_LIMIT", streak_res["reasons"])

        # 2) Net-loss multiple triggers day stop at 2 * 40 = 80 pts
        net_res = reduce_stops(
            "SHFE.ru2705",
            "2026-12-22",
            loss=Decimal("80"),
            stop_streak=1,
            continuation_stopped=False,
            day_stopped=False,
            day_stopped_reason=None,
            history=[],
            month_stop=None,
            calendar=["2026-12-22"],
            stop_offset="40",
            trade=eff_cfg,
        )
        self.assertTrue(net_res["state"]["day_stopped"])
        self.assertEqual(net_res["state"]["day_stopped_reason"], NET_LOSS_REASON.format(threshold="80"))
        self.assertIn("NET_LOSS_LIMIT", net_res["reasons"])

        # 3) Protection activation triggers day_stop when protect_stop_day=True
        st = default_symbol_state()
        pos = {
            "direction": "LONG",
            "owned": 1,
            "actual_qty": 1,
            "theory": "20020.0",
            "stop": "40.0",
            "profit": "145.0",
            "peak": "140.0",
            "protected": True,
            "half_stage": 0,
            "exit_target": 0,
            "entry_kind": "NORMAL_ENTRY",
        }
        _apply_protect_event_side_effects(
            state=st,
            updated_pos=pos,
            events=[{"reason": "PROTECTION_ACTIVATED"}, {"reason": "PROTECTED_FLOOR", "remaining": 0, "move": "70"}],
            tick={"last": "20090"},
            wall_dt=datetime(2026, 12, 21, 22, 19, 15, tzinfo=_BJ),
            contract_id="SHFE.ru2705",
            trading_day="2026-12-22",
            eff_spec={"open_offset": "160", "stop_offset": "40", "profit_offset": "145"},
            eff_settings=eff_cfg,
            calendar=None,
        )
        self.assertTrue(st["day_stop"])
        self.assertEqual(st["day_stop_reason"], "利润保护触发")

        # 3b) PROTECTION_ACTIVATED + TAKE_PROFIT records "止盈触发"; TRAILING_STOP & continuation STOP_LOSS also record reason
        st_tp = default_symbol_state()
        _apply_protect_event_side_effects(
            state=st_tp,
            updated_pos=pos,
            events=[{"reason": "PROTECTION_ACTIVATED"}, {"reason": "TAKE_PROFIT", "remaining": 0, "move": "145"}],
            tick={"last": "20165"},
            wall_dt=datetime(2026, 12, 21, 22, 19, 15, tzinfo=_BJ),
            contract_id="SHFE.ru2705",
            trading_day="2026-12-22",
            eff_spec={"open_offset": "160", "stop_offset": "40", "profit_offset": "145"},
            eff_settings=eff_cfg,
            calendar=None,
        )
        self.assertTrue(st_tp["day_stop"])
        self.assertEqual(st_tp["day_stop_reason"], "止盈触发")

        st_tr = default_symbol_state()
        _apply_protect_event_side_effects(
            state=st_tr,
            updated_pos=pos,
            events=[{"reason": "TRAILING_STOP", "remaining": 0, "move": "120"}],
            tick={"last": "20140"},
            wall_dt=datetime(2026, 12, 21, 22, 19, 15, tzinfo=_BJ),
            contract_id="SHFE.ru2705",
            trading_day="2026-12-22",
            eff_spec={"open_offset": "160", "stop_offset": "40", "profit_offset": "145"},
            eff_settings=eff_cfg,
            calendar=None,
        )
        self.assertTrue(st_tr["day_stop"])
        self.assertEqual(st_tr["day_stop_reason"], "移动止盈触发")

        st_cont = default_symbol_state()
        cont_pos = dict(pos, entry_kind="CONTINUATION_ENTRY", protected=False)
        _apply_protect_event_side_effects(
            state=st_cont,
            updated_pos=cont_pos,
            events=[{"reason": "STOP_LOSS", "remaining": 0}],
            tick={"last": "19980"},
            wall_dt=datetime(2026, 12, 21, 22, 19, 15, tzinfo=_BJ),
            contract_id="SHFE.ru2705",
            trading_day="2026-12-22",
            eff_spec={"open_offset": "160", "stop_offset": "40", "profit_offset": "145"},
            eff_settings=eff_cfg,
            calendar=None,
        )
        self.assertTrue(st_cont["day_stop"])
        self.assertEqual(st_cont["day_stop_reason"], "延续单止损停开")

        # 4) ordinary_entry blocks on no_chase_after_act once high >= 20020 + 145*0.8 = 20136
        st_nc = default_symbol_state()
        decision = ordinary_entry(
            st_nc,
            {"wall_time": "2026-12-21T22:19:18+08:00"},
            {
                "session_open": "2026-12-21T21:00:00+08:00",
                "session_close": "2026-12-21T23:00:00+08:00",
                "opening_session": True,
                "tick": {
                    "last": "20090",
                    "day_high": "20160",
                    "day_low": "19860",
                    "native_time": "2026-12-21T22:19:18+08:00",
                    "candle_id": "2026-12-21 22:19",
                },
            },
            {
                "open_offset": "160",
                "stop_offset": "40",
                "profit_offset": "145",
                "order_volume": 1,
                "half_close_ratio": "0.4",
                "hysteresis_points": "0",
            },
            eff_cfg,
            active_symbols=1,
            open_symbols=0,
        )
        self.assertEqual(decision["reason"], "NO_CHASE_AFTER_ACT")


if __name__ == "__main__":
    unittest.main()
