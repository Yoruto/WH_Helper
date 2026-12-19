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


def _make_snap(contract_id: str, last: float, bid1: float, ask1: float, tick_size: str = "5"):
    symbol = contract_id.split(".")[-1]
    exchange = contract_id.split(".")[0]
    return normalize_ctp_depth(
        {
            "InstrumentID": symbol,
            "ExchangeID": exchange,
            "ActionDay": "20261215",
            "TradingDay": "20261215",
            "UpdateTime": "14:59:50",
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
        snap = _make_snap("SHFE.ru2701", 16950.0, 16945.0, 16950.0, tick_size="5")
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
        self.assertFalse(shfe_night.force_close_at_end)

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


if __name__ == "__main__":
    unittest.main()
