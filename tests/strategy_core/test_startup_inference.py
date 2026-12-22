"""Offline unit tests for startup trade inference aligned with OnlineTrader."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sys
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from bridges.mock import MockBridge
from contracts import AccountSnapshot, Trade
from strategy_core.dsv.business_statistics import NET_LOSS_REASON, STREAK_LOSS_REASON
from strategy_core.market.market_data import normalize_ctp_depth
from strategy_core.runtime import MultiSymbolRunner, default_trade_settings, run_once
from strategy_core.state import (
    apply_startup_trade_inference,
    default_symbol_state,
    summarize_today_trades,
)

_BJ = timezone(timedelta(hours=8))

_RU_SPEC = {
    "name": "橡胶(上期所)",
    "contract_id": "SHFE.ru2705",
    "wh6_code": "ru2705",
    "tick_size": "5",
    "multiplier": "10",
    "open_offset": "160",
    "stop_offset": "40",
    "profit_offset": "145",
    "half_close_ratio": "0.4",
    "order_volume": 1,
}


def _ru_night_trades_two_losses() -> list[Trade]:
    return [
        Trade("t1", "o1", "SHFE.ru2705", "BUY", "OPEN", 1, Decimal("20015"), "21:05:23"),
        Trade("t2", "o2", "SHFE.ru2705", "SELL", "CLOSE_TODAY", 1, Decimal("19975"), "21:05:55"),
        Trade("t3", "o3", "SHFE.ru2705", "BUY", "OPEN", 1, Decimal("20020"), "21:07:04"),
        Trade("t4", "o4", "SHFE.ru2705", "SELL", "CLOSE_TODAY", 1, Decimal("19980"), "21:10:27"),
    ]


def _make_account(trades: list[Trade] | None, *, trades_complete: bool = True) -> AccountSnapshot:
    return AccountSnapshot(
        captured_at="2026-12-21T21:29:00+08:00",
        equity=Decimal("900000"),
        available=Decimal("850000"),
        risk_ratio=Decimal("0.05"),
        margin=Decimal("50000"),
        frozen_margin=Decimal("0"),
        positions=[],
        orders=[],
        trades=trades,
        extra={
            "positions_complete": True,
            "orders_complete": True,
            "trades_complete": trades_complete,
        },
    )


def _make_ru_quote(last: float = 20020.0) -> object:
    return normalize_ctp_depth(
        {
            "InstrumentID": "ru2705",
            "ExchangeID": "SHFE",
            "ActionDay": "20261221",
            "TradingDay": "20261222",
            "UpdateTime": "21:29:37",
            "UpdateMillisec": 0,
            "LastPrice": last,
            "BidPrice1": last - 5.0,
            "AskPrice1": last,
            "HighestPrice": 20070.0,
            "LowestPrice": 19860.0,
            "UpperLimitPrice": 21510.0,
            "LowerLimitPrice": 18695.0,
        },
        contract_id="SHFE.ru2705",
        source_epoch=1,
        recv_seq=1,
        received_mono_ns=time.monotonic_ns(),
        tick_size="5",
    )


class StartupInferenceTests(unittest.TestCase):
    def test_ru2705_two_night_losses_trigger_day_stop_without_restoring_position(self) -> None:
        settings = default_trade_settings()
        trades = [
            *_ru_night_trades_two_losses(),
            Trade("t5", "o5", "SHFE.ru2705", "BUY", "OPEN", 1, Decimal("20015"), "21:29:37"),
        ]
        summary = summarize_today_trades(
            contract_id="SHFE.ru2705",
            spec=_RU_SPEC,
            trade_settings=settings,
            trading_day="2026-12-22",
            today_trades=trades,
        )
        self.assertEqual(summary["target_count"], 3)
        self.assertEqual(summary["net_loss"], "80")
        self.assertEqual(summary["stop_streak"], 2)
        self.assertTrue(summary["day_stop"])
        self.assertEqual(summary["day_stop_reason"], NET_LOSS_REASON.format(threshold="80"))
        self.assertTrue(summary["night_had_open_fill"])

    def test_consecutive_loss_stop_triggers_even_below_net_loss_threshold(self) -> None:
        settings = default_trade_settings()
        trades = [
            Trade("t1", "o1", "SHFE.ru2705", "BUY", "OPEN", 1, Decimal("20000"), "21:01:00"),
            Trade("t2", "o2", "SHFE.ru2705", "SELL", "CLOSE_TODAY", 1, Decimal("20010"), "21:02:00"),
            Trade("t3", "o3", "SHFE.ru2705", "BUY", "OPEN", 1, Decimal("20020"), "21:05:23"),
            Trade("t4", "o4", "SHFE.ru2705", "SELL", "CLOSE_TODAY", 1, Decimal("19980"), "21:05:55"),
            Trade("t5", "o5", "SHFE.ru2705", "BUY", "OPEN", 1, Decimal("20020"), "21:07:04"),
            Trade("t6", "o6", "SHFE.ru2705", "SELL", "CLOSE_TODAY", 1, Decimal("19980"), "21:10:27"),
        ]
        summary = summarize_today_trades(
            contract_id="SHFE.ru2705",
            spec=_RU_SPEC,
            trade_settings=settings,
            trading_day="2026-12-22",
            today_trades=trades,
        )
        self.assertEqual(summary["net_loss"], "70")
        self.assertEqual(summary["stop_streak"], 2)
        self.assertTrue(summary["day_stop"])
        self.assertEqual(summary["day_stop_reason"], STREAK_LOSS_REASON.format(count=2))

    def test_incomplete_trades_do_not_infer_or_lock_day(self) -> None:
        st = default_symbol_state()
        acct = _make_account(_ru_night_trades_two_losses(), trades_complete=False)
        warn = apply_startup_trade_inference(
            st,
            contract_id="SHFE.ru2705",
            account=acct,
            spec=_RU_SPEC,
            trade_settings=default_trade_settings(),
            trading_day="2026-12-22",
        )
        self.assertIsNone(warn)
        self.assertIsNone(st["startup_inferred_day"])
        self.assertEqual(st["net_loss"], "0")
        self.assertFalse(st["day_stop"])

    def test_existing_complete_local_state_is_not_overwritten(self) -> None:
        st = default_symbol_state()
        st["trading_day"] = "2026-12-22"
        st["target_count"] = 2
        st["net_loss"] = "40"
        st["stop_streak"] = 1
        st["fills"] = [{"trading_day": "2026-12-22", "trade_key": "ord-o1"}]
        acct = _make_account(_ru_night_trades_two_losses(), trades_complete=True)
        warn = apply_startup_trade_inference(
            st,
            contract_id="SHFE.ru2705",
            account=acct,
            spec=_RU_SPEC,
            trade_settings=default_trade_settings(),
            trading_day="2026-12-22",
        )
        self.assertIsNone(warn)
        self.assertEqual(st["startup_inferred_day"], "2026-12-22")
        self.assertEqual(st["net_loss"], "40")
        self.assertEqual(st["stop_streak"], 1)
        self.assertFalse(st["day_stop"])

    def test_shfe_skips_close_yesterday_and_bare_close(self) -> None:
        trades = [
            Trade("t1", "o1", "SHFE.ru2705", "BUY", "OPEN", 1, Decimal("20020"), "21:05:00"),
            Trade("t2", "o2", "SHFE.ru2705", "SELL", "CLOSE_YESTERDAY", 1, Decimal("19900"), "21:06:00"),
            Trade("t3", "o3", "SHFE.ru2705", "SELL", "CLOSE", 1, Decimal("19900"), "21:07:00"),
        ]
        summary = summarize_today_trades(
            contract_id="SHFE.ru2705",
            spec=_RU_SPEC,
            trade_settings=default_trade_settings(),
            trading_day="2026-12-22",
            today_trades=trades,
        )
        self.assertEqual(summary["net_loss"], "0")
        self.assertEqual(summary["stop_streak"], 0)
        self.assertFalse(summary["day_stop"])

    def test_partial_fills_and_night_to_morning_order(self) -> None:
        trades = [
            # Provide out of order to verify night-session-aware chronological sort.
            Trade("t3", "o2", "SHFE.ru2705", "SELL", "CLOSE_TODAY", 2, Decimal("19975"), "09:05:00"),
            Trade("t1", "o1", "SHFE.ru2705", "BUY", "OPEN", 1, Decimal("20015"), "21:05:23"),
            Trade("t2", "o1", "SHFE.ru2705", "BUY", "OPEN", 1, Decimal("20025"), "00:15:00"),
        ]
        summary = summarize_today_trades(
            contract_id="SHFE.ru2705",
            spec=_RU_SPEC,
            trade_settings=default_trade_settings(),
            trading_day="2026-12-22",
            today_trades=trades,
        )
        self.assertEqual(summary["target_count"], 1)
        self.assertEqual(summary["net_loss"], "45")
        self.assertEqual(summary["stop_streak"], 1)

    def test_run_once_blocks_third_entry_using_fresh_state_and_broker_trades(self) -> None:
        st = default_symbol_state()
        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        acct = _make_account(_ru_night_trades_two_losses(), trades_complete=True)
        out, res = run_once(
            state=st,
            snapshot=_make_ru_quote(20020.0),
            account=acct,
            frame={"wall_time": "2026-12-21T21:29:37+08:00"},
            spec=_RU_SPEC,
            settings=default_trade_settings(),
            bridge=bridge,
            contract_id="SHFE.ru2705",
        )
        self.assertIsNone(res)
        self.assertTrue(st["day_stop"])
        self.assertEqual(st["net_loss"], "80")
        self.assertEqual(st["stop_streak"], 2)
        self.assertIsNone(st["position"])
        self.assertEqual(out["decision"]["reason"], "DAY_STOP")
        self.assertTrue(any(w.startswith("STARTUP_INFERRED(") for w in out["warnings"]))

    def test_reconcile_now_infers_flat_contract_from_broker_trades(self) -> None:
        import tempfile

        class _FixedTradesBridge(MockBridge):
            def __init__(self, snap: AccountSnapshot) -> None:
                super().__init__(auto_fill=True)
                self._snap = snap

            def get_account(self) -> AccountSnapshot:
                return self._snap

        class _NoopFeed:
            def start(self, contracts) -> None:
                return None

            def poll_supervision(self) -> None:
                return None

            def drain_snapshots(self) -> list:
                return []

            def status(self) -> dict:
                return {"state": "CONNECTED"}

            def close(self) -> None:
                return None

        with tempfile.TemporaryDirectory() as tmp:
            bridge = _FixedTradesBridge(_make_account(_ru_night_trades_two_losses(), trades_complete=True))
            bridge.connect()
            runner = MultiSymbolRunner(
                symbols=[_RU_SPEC],
                state_path=Path(tmp) / "state.json",
                ctp_front="",
                broker_id="9999",
                settings=default_trade_settings(),
                bridge=bridge,
                market_feed=_NoopFeed(),
            )
            events = runner.reconcile_now(now=datetime(2026, 12, 21, 21, 29, 0, tzinfo=_BJ))
            st = runner.state_by_symbol["SHFE.ru2705"]
            self.assertTrue(st["day_stop"])
            self.assertEqual(st["net_loss"], "80")
            self.assertEqual(st["stop_streak"], 2)
            self.assertEqual(len(events), 1)
            self.assertTrue(any(w.startswith("STARTUP_INFERRED(") for w in events[0]["outcome"]["warnings"]))

    def test_orders_fill_fallback_uses_actual_fill_price_when_2412_unavailable(self) -> None:
        from bridges.wh6.bridge import derive_trades_from_wh6_orders

        raw_orders = [
            {
                "时间": "21:38:50",
                "合约": "ao2702",
                "买卖": "买",
                "开平": "开",
                "委托价": "2680",
                "成交价": "2684.0",
                "已成交": "7",
                "合同号": "O1",
            },
            {
                "时间": "21:38:57",
                "合约": "ao2702",
                "买卖": "卖",
                "开平": "平今",
                "委托价": "2685",
                "成交价": "2683.0",
                "已成交": "3",
                "合同号": "O2",
            },
            {
                "时间": "21:47:06",
                "合约": "ao2702",
                "买卖": "卖",
                "开平": "平今",
                "委托价": "2680",
                "成交价": "2677.0",
                "已成交": "4",
                "合同号": "O3",
            },
        ]
        derived = derive_trades_from_wh6_orders(raw_orders, reverse_map={"AO2702": "SHFE.ao2702"})
        self.assertEqual(len(derived), 3)
        self.assertEqual(derived[0].price, Decimal("2684.0"))
        acct = AccountSnapshot(
            captured_at="2026-12-21T23:00:00+08:00",
            equity=Decimal("900000"),
            available=Decimal("850000"),
            risk_ratio=Decimal("0.05"),
            positions=[],
            orders=[],
            trades=None,
            extra={
                "positions_complete": True,
                "orders_complete": True,
                "trades_complete": False,
                "order_fill_trades": derived,
            },
        )
        ao_spec = {
            "contract_id": "SHFE.ao2702",
            "open_offset": "20",
            "stop_offset": "6",
            "profit_offset": "18",
        }
        st = default_symbol_state()
        warn = apply_startup_trade_inference(
            st,
            contract_id="SHFE.ao2702",
            account=acct,
            spec=ao_spec,
            trade_settings=default_trade_settings(),
            trading_day="2026-12-22",
        )
        self.assertIsNotNone(warn)
        assert warn is not None
        self.assertIn("orders_fill_fallback", warn)
        self.assertEqual(st["net_loss"], "8")
        self.assertEqual(st["stop_streak"], 2)
        self.assertTrue(st["day_stop"])
        self.assertEqual(st["day_stop_reason"], STREAK_LOSS_REASON.format(count=2))


if __name__ == "__main__":
    unittest.main()
