"""Phase 1 regression tests for external fact synchronization across WH6/Mock, CTP quotes, Core, and MainContract."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from bridges.mock import MockBridge
from bridges.wh6.bridge import (
    WH6Bridge,
    normalize_wh6_orders,
    normalize_wh6_positions,
    normalize_wh6_trades,
)
from bridges.wh6.guard import WH6ProcessInfo
from bridges.wh6.reader import AccountSnapshot as WH6RawSnapshot
from contracts import AccountSnapshot, Order, OrderStatus, Position, Trade
from strategy_core.execution.policy import select_price
from strategy_core.market.ctp_adapter import snapshot_to_dsv_tick
from strategy_core.market.market_data import MarketQuoteSnapshot, normalize_ctp_depth
from strategy_core.runtime.context_helpers import _canonical_policy_market
from strategy_core.runtime.order_dispatch import _plan_close_offsets
from strategy_core.runtime.runner import MultiSymbolRunner, run_once
from strategy_core.scheduling.sessions import SessionWindow
from strategy_core.state import default_symbol_state, reconcile_symbol_state
from strategy_core.state.reconcile import order_remaining_qty
from workbench.services.main_contract_service import parse_sina_main_contract

_BJ = timezone(timedelta(hours=8))


def _fake_proc() -> WH6ProcessInfo:
    return WH6ProcessInfo(
        pid=4242,
        exe_path=r"C:\sim\mytrader_wh.exe",
        main_hwnd=1001,
        wh6_version="6.8.964",
        masked_account="131*****959",
        caption="文华财经wh6(模拟版) 131*****959",
    )


def _day_session(day: str = "2026-12-22") -> SessionWindow:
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


class _BatchFeed:
    def __init__(self, batches: list[list]) -> None:
        self._batches = list(batches)

    def start(self, contracts) -> None:
        del contracts

    def poll_supervision(self) -> None:
        return None

    def drain_snapshots(self) -> list:
        return self._batches.pop(0) if self._batches else []

    def status(self) -> dict:
        return {"state": "READY"}

    def close(self) -> None:
        return None


class WH6FactNormalizationTests(unittest.TestCase):
    def test_2410_live_columns_preserve_available_today_available_and_margin(self) -> None:
        rows = [
            {
                "品种": "橡胶",
                "合约": "ru2705",
                "方向": "多",
                "总仓": "3",
                "可用": "2",
                "今仓": "2",
                "今可用": "1",
                "开仓均价": "20,100.0",
                "保证金": "18,059",
            },
            {
                "品种": "白银",
                "合约": "ag2702",
                "方向": "空",
                "总仓": "2",
                "今仓": "1",
                "开仓均价": "7,500",
                # Intentionally omit 可用 / 今可用 / 保证金
            },
        ]
        positions = normalize_wh6_positions(
            rows,
            reverse_map={"ru2705": "SHFE.ru2705", "ag2702": "SHFE.ag2702"},
        )
        assert positions is not None
        self.assertEqual(len(positions), 2)
        p0, p1 = positions
        self.assertEqual(p0.available_qty, 2)
        self.assertEqual(p0.today_available_qty, 1)
        self.assertEqual(p0.margin, Decimal("18059"))
        # Missing available / margin MUST remain None, never fabricated as total_qty or 0
        self.assertIsNone(p1.available_qty)
        self.assertIsNone(p1.today_available_qty)
        self.assertIsNone(p1.margin)

    def test_2411_live_columns_preserve_cancelable_canceled_and_unknown_filled(self) -> None:
        rows = [
            {
                "时间": "10:01:00",
                "合约": "ru2705",
                "状态": "部成",
                "买卖": "买",
                "开平": "开",
                "委托价": "20100",
                "委托量": "10",
                "可撤": "5",
                "已成交": "3",
                "已撤单": "2",
                "合同号": "ORD-1",
            },
            {
                "时间": "10:02:00",
                "合约": "ru2705",
                "状态": "已报",
                "买卖": "买",
                "开平": "开",
                "委托价": "20100",
                "委托量": "4",
                "可撤": "0",
                "已成交": "",
                "已撤单": "",
                "合同号": "ORD-2",
            },
        ]
        orders = normalize_wh6_orders(rows, reverse_map={"ru2705": "SHFE.ru2705"})
        assert orders is not None
        o0, o1 = orders
        self.assertEqual(o0.filled_quantity, 3)
        self.assertTrue(o0.filled_quantity_known)
        self.assertEqual(o0.canceled_quantity, 2)
        self.assertEqual(o0.cancelable_quantity, 5)
        self.assertEqual(order_remaining_qty(o0), 5)

        self.assertFalse(o1.filled_quantity_known)
        self.assertEqual(o1.cancelable_quantity, 0)
        self.assertIsNone(o1.canceled_quantity)
        self.assertEqual(order_remaining_qty(o1), 4)

    def test_2412_live_columns_preserve_close_profits_and_commission(self) -> None:
        rows = [
            {
                "时间": "10:00:01",
                "合约": "ru2705",
                "买卖": "买",
                "开平": "开",
                "成交价": "20100",
                "成交量": "1",
                "平仓盈亏(逐笔)": "",
                "平仓盈亏(盯市)": "",
                "手续费": "3.00",
                "合同号": "O1",
                "主场号": "M1",
            },
            {
                "时间": "10:05:01",
                "合约": "ru2705",
                "买卖": "卖",
                "开平": "平今",
                "成交价": "20150",
                "成交量": "1",
                "平仓盈亏(逐笔)": "500.00",
                "平仓盈亏(盯市)": "480.00",
                "手续费": "3.00",
                "合同号": "O2",
                "主场号": "M2",
            },
        ]
        trades = normalize_wh6_trades(rows, reverse_map={"ru2705": "SHFE.ru2705"})
        assert trades is not None
        self.assertIsNone(trades[0].close_profit_by_trade)
        self.assertIsNone(trades[0].close_profit_by_mark)
        self.assertEqual(trades[0].commission, Decimal("3.00"))
        self.assertEqual(trades[1].close_profit_by_trade, Decimal("500.00"))
        self.assertEqual(trades[1].close_profit_by_mark, Decimal("480.00"))
        self.assertEqual(trades[1].commission, Decimal("3.00"))

    def test_build_account_snapshot_separates_flat_frozen_and_unknown_position_margin(self) -> None:
        bridge = WH6Bridge(dry_run=True, auto_start_watchdog=False, contract_map={"SHFE.ru2705": "ru2705"})

        # 1) Verified empty positions with active open-order freeze -> margin=0, frozen_margin=total_occupied
        raw_flat = WH6RawSnapshot(
            captured_at="2026-12-22T10:00:00+08:00",
            process=_fake_proc(),
            account_hwnd=2001,
            account_window_minimized=False,
            current_contract="ru2705",
            funds={"equity": Decimal("100000"), "available": Decimal("82000"), "risk_ratio": Decimal("0.18")},
            positions=[],
            orders=[],
            trades=None,
            positions_complete=True,
            orders_complete=True,
            trades_complete=False,
        )
        snap_flat = bridge._build_account_snapshot(raw_flat, orders_filter_mode="ALL")
        self.assertEqual(snap_flat.margin, Decimal("0"))
        self.assertEqual(snap_flat.frozen_margin, Decimal("18000"))
        self.assertEqual(snap_flat.extra["margin_source"], "EMPTY_POSITIONS")

        # 2) Non-empty positions with readable 保证金 column -> exact split
        raw_pos = WH6RawSnapshot(
            captured_at="2026-12-22T10:01:00+08:00",
            process=_fake_proc(),
            account_hwnd=2001,
            account_window_minimized=False,
            current_contract="ru2705",
            funds={"equity": Decimal("100000"), "available": Decimal("70000"), "risk_ratio": Decimal("0.30")},
            positions=[{"合约": "ru2705", "方向": "多", "总仓": "1", "今仓": "1", "保证金": "18,000"}],
            orders=[],
            trades=None,
            positions_complete=True,
            orders_complete=True,
            trades_complete=False,
        )
        snap_pos = bridge._build_account_snapshot(raw_pos, orders_filter_mode="ALL")
        self.assertEqual(snap_pos.margin, Decimal("18000"))
        self.assertEqual(snap_pos.frozen_margin, Decimal("12000"))
        self.assertEqual(snap_pos.extra["margin_source"], "POSITIONS_TABLE")

        # 3) Non-empty positions missing 保证金 column -> margin/frozen_margin stay None (never pretend frozen=0)
        raw_missing_margin = WH6RawSnapshot(
            captured_at="2026-12-22T10:02:00+08:00",
            process=_fake_proc(),
            account_hwnd=2001,
            account_window_minimized=False,
            current_contract="ru2705",
            funds={"equity": Decimal("100000"), "available": Decimal("70000"), "risk_ratio": Decimal("0.30")},
            positions=[{"合约": "ru2705", "方向": "多", "总仓": "1", "今仓": "1"}],
            orders=[],
            trades=None,
            positions_complete=True,
            orders_complete=True,
            trades_complete=False,
        )
        snap_missing = bridge._build_account_snapshot(raw_missing_margin, orders_filter_mode="ALL")
        self.assertIsNone(snap_missing.margin)
        self.assertIsNone(snap_missing.frozen_margin)
        self.assertEqual(snap_missing.extra["margin_source"], "TOTAL_OCCUPIED_ONLY")
        self.assertEqual(snap_missing.extra["total_occupied_margin"], "30000")


class CloseAvailabilityAndCancelGuardTests(unittest.TestCase):
    def test_close_capped_by_broker_available_without_double_deduction(self) -> None:
        st = default_symbol_state()
        # Case A: total=3, no active close orders, broker available=2 -> closes only 2
        acct_a = AccountSnapshot(
            captured_at="2026-12-22T10:00:00+08:00",
            positions=[
                Position(
                    contract="DCE.y2705",
                    direction="LONG",
                    today_qty=3,
                    yesterday_qty=0,
                    total_qty=3,
                    available_qty=2,
                    today_available_qty=2,
                )
            ],
            orders=[],
        )
        routes_a = _plan_close_offsets(
            state=st,
            contract_id="DCE.y2705",
            direction="LONG",
            trading_day="2026-12-22",
            account=acct_a,
            close_lots=3,
        )
        self.assertEqual(routes_a, [("CLOSE", 2)])

        # Case B: total=2, 1 active close order already frozen by broker -> broker available=1 -> closes 1 (not 0!)
        acct_b = AccountSnapshot(
            captured_at="2026-12-22T10:00:00+08:00",
            positions=[
                Position(
                    contract="DCE.y2705",
                    direction="LONG",
                    today_qty=2,
                    yesterday_qty=0,
                    total_qty=2,
                    available_qty=1,
                    today_available_qty=1,
                )
            ],
            orders=[
                Order(
                    order_id="CL-1",
                    contract="DCE.y2705",
                    side="SELL",
                    offset="CLOSE",
                    quantity=1,
                    filled_quantity=0,
                    status=OrderStatus.SUBMITTED,
                    canceled_quantity=0,
                    cancelable_quantity=1,
                )
            ],
        )
        routes_b = _plan_close_offsets(
            state=st,
            contract_id="DCE.y2705",
            direction="LONG",
            trading_day="2026-12-22",
            account=acct_b,
            close_lots=2,
        )
        self.assertEqual(routes_b, [("CLOSE", 1)])

        # Case C: SHFE today_qty=2, yesterday_qty=1, today_available=1, available=2 -> CLOSE_TODAY capped at 1
        acct_c = AccountSnapshot(
            captured_at="2026-12-22T10:00:00+08:00",
            positions=[
                Position(
                    contract="SHFE.ru2705",
                    direction="LONG",
                    today_qty=2,
                    yesterday_qty=1,
                    total_qty=3,
                    available_qty=2,
                    today_available_qty=1,
                )
            ],
            orders=[],
        )
        routes_c = _plan_close_offsets(
            state=st,
            contract_id="SHFE.ru2705",
            direction="LONG",
            trading_day="2026-12-22",
            account=acct_c,
            close_lots=2,
        )
        self.assertEqual(routes_c, [("CLOSE_TODAY", 1), ("CLOSE", 1)])

    def test_zero_cancelable_skips_cancel_and_unknown_filled_warns(self) -> None:
        bridge = MockBridge(auto_fill=False)
        bridge.connect()
        st = default_symbol_state()
        st["pending_order"] = {
            "child_order_id": "cid-1",
            "client_order_id": "cid-1",
            "order_id": "ORD-Z0",
            "native_id": "ORD-Z0",
            "contract_id": "SHFE.ru2705",
            "effect": "OPEN",
            "direction": "LONG",
            "original_qty": 2,
            "filled_qty": 1,
            "reported_fill_qty": 1,
            "send_state": "NATIVE_SEEN",
            "broker_state": "ALIVE",
            "terminal_confirmed": False,
            "submitted_at": time.time() - 120.0,
            "trading_day": "2026-12-22",
        }
        acct = AccountSnapshot(
            captured_at="2026-12-22T10:02:00+08:00",
            equity=Decimal("1000000"),
            available=Decimal("900000"),
            risk_ratio=Decimal("0.10"),
            margin=Decimal("0"),
            frozen_margin=Decimal("10000"),
            positions=[],
            orders=[
                Order(
                    order_id="ORD-Z0",
                    contract="SHFE.ru2705",
                    side="BUY",
                    offset="OPEN",
                    quantity=2,
                    filled_quantity=0,
                    status=OrderStatus.PARTIAL,
                    cancelable_quantity=0,
                    filled_quantity_known=False,
                )
            ],
            trades=[],
            extra={"positions_complete": True, "orders_complete": True, "trades_complete": True, "stale": False},
        )
        snap = normalize_ctp_depth(
            {
                "InstrumentID": "ru2705",
                "ActionDay": "20261222",
                "TradingDay": "20261222",
                "UpdateTime": "10:02:00",
                "UpdateMillisec": 0,
                "LastPrice": 20100.0,
                "BidPrice1": 20095.0,
                "AskPrice1": 20100.0,
                "HighestPrice": 20150.0,
                "LowestPrice": 20050.0,
                "UpperLimitPrice": 21000.0,
                "LowerLimitPrice": 19000.0,
            },
            contract_id="SHFE.ru2705",
            source_epoch=1,
            recv_seq=1,
            received_mono_ns=time.monotonic_ns(),
            tick_size="5",
        )
        out, res = run_once(
            state=st,
            snapshot=snap,
            account=acct,
            frame={"wall_time": "2026-12-22T10:02:00+08:00"},
            spec={"contract_id": "SHFE.ru2705", "tick_size": "5", "multiplier": "10", "order_volume": 1},
            settings={"pending_cancel_seconds": 30, "block_trading_breaks": False},
            bridge=bridge,
            session_window=_day_session(),
        )
        self.assertIsNone(res)
        self.assertEqual(out["decision"]["reason"], "PENDING_ORDER_ACTIVE")
        warns = out["decision"]["warnings"]
        self.assertTrue(any(w == "ORDER_FILLED_QUANTITY_UNKNOWN:ORD-Z0" for w in warns))
        self.assertTrue(any(w == "CANCEL_SKIPPED_ZERO_CANCELABLE:ORD-Z0" for w in warns))
        # Known prior filled_qty=1 must not regress to 0
        self.assertEqual(st["pending_order"]["filled_qty"], 1)


class CtpQuoteQualityAndTimingTests(unittest.TestCase):
    def test_valid_ctp_quote_maps_to_contiguous_policy_and_preserves_none_oi(self) -> None:
        snap = normalize_ctp_depth(
            {
                "InstrumentID": "ru2705",
                "ActionDay": "20261222",
                "TradingDay": "20261222",
                "UpdateTime": "10:05:00",
                "UpdateMillisec": 500,
                "LastPrice": 20100.0,
                "BidPrice1": 20095.0,
                "AskPrice1": 20100.0,
                "HighestPrice": 20120.0,
                "LowestPrice": 20000.0,
                "UpperLimitPrice": 21000.0,
                "LowerLimitPrice": 19000.0,
                "OpenInterest": None,
            },
            contract_id="SHFE.ru2705",
            source_epoch=1,
            recv_seq=7,
            received_mono_ns=time.monotonic_ns(),
            tick_size="5",
        )
        self.assertEqual(snap.quality, "VALID")
        self.assertIsNone(snap.open_interest)
        tick = snapshot_to_dsv_tick(snap, tick_size="5")
        self.assertEqual(tick["quality"], "VALID")
        self.assertIsNone(tick["open_interest"])
        policy_market = _canonical_policy_market(tick)
        self.assertEqual(policy_market["quality"], "CONTIGUOUS")
        self.assertTrue(policy_market["complete"])
        self.assertTrue(policy_market["fresh"])
        prop = select_price("BUY", policy_market)
        self.assertTrue(prop["allowed"])
        self.assertEqual(prop["price"], "20100")

    def test_invalid_quote_blocks_entry_does_not_pollute_bars_and_allows_scheduled_close(self) -> None:
        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        spec = {
            "contract_id": "SHFE.ru2705",
            "tick_size": "5",
            "multiplier": "10",
            "open_offset": "20",
            "stop_offset": "10",
            "profit_offset": "40",
            "order_volume": 1,
        }
        invalid_snap = normalize_ctp_depth(
            {
                "InstrumentID": "ru2705",
                "ActionDay": "20261222",
                "TradingDay": "20261222",
                "UpdateTime": "10:05:00",
                "LastPrice": 20100.0,
                "HighestPrice": 20000.0,
                "LowestPrice": 20200.0,  # Inverted -> INVALID
                "UpperLimitPrice": 21000.0,
                "LowerLimitPrice": 19000.0,
            },
            contract_id="SHFE.ru2705",
            source_epoch=1,
            recv_seq=1,
            received_mono_ns=time.monotonic_ns(),
            tick_size="5",
        )
        self.assertEqual(invalid_snap.quality, "INVALID")

        with tempfile.TemporaryDirectory() as tmp:
            runner = MultiSymbolRunner(
                symbols=[spec],
                settings={"block_trading_breaks": False, "geometry_filter_enabled": False},
                bridge=bridge,
                market_feed=_BatchFeed([[invalid_snap]]),
                state_path=Path(tmp) / "state.json",
            )
            events = runner.step(now=datetime(2026, 12, 22, 10, 5, 0, tzinfo=_BJ))
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["outcome"]["decision"]["reason"], "QUOTE_INVALID")
            self.assertEqual(len(bridge.submitted_intents), 0)
            self.assertNotIn("SHFE.ru2705", runner._last_snapshots)
            self.assertIsNone(runner.aggregators["SHFE.ru2705"].current)

        # Scheduled close MUST still fire even when quote is INVALID
        bridge.seed_position("SHFE.ru2705", "LONG", today_qty=1)
        st_pos = default_symbol_state()
        st_pos["position"] = {
            "direction": "LONG",
            "actual_qty": 1,
            "target_max_qty": 1,
            "theory": "20080",
            "stop": "10",
            "profit": "40",
            "peak": "0",
            "protected": False,
            "half_stage": 0,
            "exit_target": None,
        }
        out_close, res_close = run_once(
            state=st_pos,
            snapshot=invalid_snap,
            account=bridge.get_account(),
            frame={"wall_time": "2026-12-22T14:59:30+08:00"},
            spec=spec,
            settings={"close_before_seconds": 90, "block_trading_breaks": False},
            bridge=bridge,
            session_window=_day_session(),
        )
        self.assertEqual(out_close["decision"]["reason"], "SCHEDULED_CLOSE")
        self.assertIsNotNone(res_close)
        assert res_close is not None
        self.assertEqual(res_close.status, OrderStatus.FILLED)

    def test_missing_source_time_blocks_entry_without_wall_clock_fabrication(self) -> None:
        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        snap_no_time = MarketQuoteSnapshot(
            contract_id="SHFE.ru2705",
            source="CTP",
            source_instance="ctp-md",
            source_epoch=1,
            recv_seq=1,
            trading_day="2026-12-22",
            session_id=None,
            source_time_raw=None,
            source_time_utc=None,
            source_precision_ns=None,
            received_mono_ns=time.monotonic_ns(),
            received_utc_ns=None,
            last="20100",
            day_high="20100",
            day_low="20050",
            bid1="20095",
            ask1="20100",
            tick_size="5",
            lower_limit="19000",
            upper_limit="21000",
            quality="VALID",
        )
        st = default_symbol_state()
        out, res = run_once(
            state=st,
            snapshot=snap_no_time,
            account=bridge.get_account(),
            frame={"wall_time": "2026-12-22T10:05:00+08:00"},
            spec={
                "contract_id": "SHFE.ru2705",
                "tick_size": "5",
                "multiplier": "10",
                "open_offset": "20",
                "stop_offset": "10",
                "profit_offset": "40",
                "order_volume": 1,
            },
            settings={"block_trading_breaks": False, "geometry_filter_enabled": False},
            bridge=bridge,
            session_window=_day_session(),
        )
        self.assertEqual(out["decision"]["reason"], "QUOTE_SOURCE_TIME_MISSING")
        self.assertIsNone(res)


class MarginWiringTests(unittest.TestCase):
    def test_run_once_uses_explicit_margin_per_lot_and_symbol_margin(self) -> None:
        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        snap = normalize_ctp_depth(
            {
                "InstrumentID": "rb2705",
                "ActionDay": "20261222",
                "TradingDay": "20261222",
                "UpdateTime": "10:05:00",
                "UpdateMillisec": 0,
                "LastPrice": 3521.0,
                "BidPrice1": 3520.0,
                "AskPrice1": 3521.0,
                "HighestPrice": 3521.0,
                "LowestPrice": 3500.0,
                "UpperLimitPrice": 3800.0,
                "LowerLimitPrice": 3200.0,
            },
            contract_id="SHFE.rb2705",
            source_epoch=1,
            recv_seq=1,
            received_mono_ns=time.monotonic_ns(),
            tick_size="1",
        )
        acct = AccountSnapshot(
            captured_at="2026-12-22T10:05:00+08:00",
            equity=Decimal("100000"),
            available=Decimal("90000"),
            risk_ratio=Decimal("0.10"),
            margin=Decimal("0"),
            frozen_margin=Decimal("0"),
            positions=[],
            orders=[],
            trades=[],
            extra={
                "positions_complete": True,
                "orders_complete": True,
                "trades_complete": True,
                "stale": False,
                "margin_per_lot": {"SHFE.rb2705": "20000"},
            },
        )
        spec = {
            "contract_id": "SHFE.rb2705",
            "tick_size": "1",
            "multiplier": "10",
            "open_offset": "20",
            "stop_offset": "10",
            "profit_offset": "40",
            "order_volume": 0,
        }
        settings = {
            "block_trading_breaks": False,
            "geometry_filter_enabled": False,
            "morning_open_gap_block_enabled": False,
            "risk_per_trade_ratio": "0",
            "min_one_lot_fallback": False,
            "total_margin_cap": "0.7",
            "max_risk_ratio": "0.85",
        }
        # all_budget = 70_000, margin_per_lot = 20_000 -> 3 lots (NOT 15% estimate ~5281 -> 13 lots)
        st = default_symbol_state()
        out, res = run_once(
            state=st,
            snapshot=snap,
            account=acct,
            frame={"wall_time": "2026-12-22T10:05:00+08:00"},
            spec=spec,
            settings=settings,
            bridge=bridge,
            session_window=_day_session(),
            active_symbols=1,
        )
        self.assertEqual(out["decision"]["reason"], "NORMAL_ENTRY")
        self.assertIsNotNone(res)
        self.assertEqual(bridge.submitted_intents[0].quantity, 3)

        # Unknown single-symbol margin on WH6 (symbol_margin=None) -> FUNDS_UNAVAILABLE (fail-closed)
        st2 = default_symbol_state()
        out2, res2 = run_once(
            state=st2,
            snapshot=snap,
            account=acct,
            frame={"wall_time": "2026-12-22T10:05:00+08:00"},
            spec=spec,
            settings=settings,
            bridge=bridge,
            session_window=_day_session(),
            active_symbols=1,
            symbol_margin=None,
        )
        self.assertEqual(out2["decision"]["reason"], "FUNDS_UNAVAILABLE")
        self.assertIsNone(res2)


class MainContractDateFreshnessTests(unittest.TestCase):
    def test_stale_main_flag_never_beats_newer_trade_date_and_weekend_works(self) -> None:
        ref_monday = date(2026, 12, 21)
        payload = "\n".join(
            [
                # Old date with is_main=1
                'var hq_str_nf_AG2701="白银2701,150000,10175,10463,10085,10263,10259,10263,10263,10239,10351,3,5,278353,803209,沪,白银,2026-12-18,1,0";',
                # Newer date with is_main=0 (or main switched)
                'var hq_str_nf_AG2702="白银2702,150000,10175,10463,10085,10263,10259,10263,10263,10239,10351,3,5,310000,900000,沪,白银,2026-12-21,0,0";',
                'var hq_str_nf_AG2704="白银2704,150000,10175,10463,10085,10263,10259,10263,10263,10239,10351,3,5,100000,200000,沪,白银,2026-12-21,0,0";',
            ]
        )
        self.assertEqual(parse_sina_main_contract(payload, "SHFE", "ag", today=ref_monday), "SHFE.ag2702")

        # Weekend query (Sunday 2026-12-20): latest available trade_date is Friday 2026-12-18 -> still resolves!
        ref_sunday = date(2026, 12, 20)
        weekend_payload = "\n".join(
            [
                'var hq_str_nf_AG2701="白银2701,150000,10175,10463,10085,10263,10259,10263,10263,10239,10351,3,5,17691,22411,沪,白银,2026-12-18,0,0";',
                'var hq_str_nf_AG2702="白银2702,150000,10175,10463,10085,10263,10259,10263,10263,10239,10351,3,5,278353,803209,沪,白银,2026-12-18,1,0";',
            ]
        )
        self.assertEqual(parse_sina_main_contract(weekend_payload, "SHFE", "ag", today=ref_sunday), "SHFE.ag2702")


if __name__ == "__main__":
    unittest.main()
