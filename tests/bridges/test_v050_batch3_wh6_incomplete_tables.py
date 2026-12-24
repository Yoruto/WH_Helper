"""Regression tests for v0.5.0 Batch 3: C1/C2/C3 WH6 incomplete table headers & columns."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from bridges.mock import MockBridge
from bridges.wh6.bridge import (
    WH6Bridge,
    derive_trades_from_wh6_orders,
    normalize_wh6_orders,
    normalize_wh6_positions,
    normalize_wh6_trades,
)
from bridges.wh6.guard import WH6ProcessInfo
from bridges.wh6.reader import AccountSnapshot as WH6RawSnapshot, _extract_table
from strategy_core.market.ctp_market import InMemoryAuxMarketFeedClient
from strategy_core.market.market_data import MarketQuoteSnapshot
from strategy_core.runtime import MultiSymbolRunner, default_symbol_spec, default_trade_settings

_BJ = timezone(timedelta(hours=8))


def _fake_proc() -> WH6ProcessInfo:
    return WH6ProcessInfo(
        pid=4321,
        exe_path=r"C:\wh6\mytrader_wh.exe",
        main_hwnd=1001,
        wh6_version="6.8.964",
        masked_account="1234****56",
        caption="文华财经wh6(模拟版) 1234****56",
    )


def _make_quote_snap(
    contract_id: str, dt: datetime, *, last: str, high: str, low: str, open_px: str
) -> MarketQuoteSnapshot:
    return MarketQuoteSnapshot(
        contract_id=contract_id,
        source="CTP",
        source_instance="test",
        source_epoch=1,
        recv_seq=1,
        trading_day=dt.strftime("%Y-%m-%d"),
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


class _FakeUIA:
    UIA_HeaderControlTypeId = 50034
    UIA_HeaderItemControlTypeId = 50035
    UIA_ListItemControlTypeId = 50007


class _FakeElArray:
    def __init__(self, items: list[_FakeEl]) -> None:
        self._items = items
        self.Length = len(items)

    def GetElement(self, idx: int) -> _FakeEl:
        return self._items[idx]


class _FakeEl:
    def __init__(self, ctype: int, name: str = "", children: list[_FakeEl] | None = None) -> None:
        self.CachedControlType = ctype
        self.CachedName = name
        self._children = children or []

    def GetCachedChildren(self):
        return _FakeElArray(self._children) if self._children else None


def _build_fake_table_el(headers: list[str], data_rows: list[list[str]]) -> _FakeEl:
    uia = _FakeUIA
    header_items = [_FakeEl(uia.UIA_HeaderItemControlTypeId, h) for h in headers]
    header_el = _FakeEl(uia.UIA_HeaderControlTypeId, "Header", header_items)
    row_els = [
        _FakeEl(
            uia.UIA_ListItemControlTypeId,
            cells[0] if cells else "",
            [_FakeEl(50020, c) for c in cells],
        )
        for cells in data_rows
    ]
    return _FakeEl(50008, "List", [header_el, *row_els])


def _wh6_snapshot_from_rows(
    *,
    positions_rows: list[dict[str, str]] | None,
    orders_rows: list[dict[str, str]] | None,
    trades_rows: list[dict[str, str]] | None = None,
    positions_complete: bool = True,
    orders_complete: bool = True,
    trades_complete: bool = False,
):
    bridge = WH6Bridge(dry_run=True, auto_start_watchdog=False, contract_map={"SHFE.ao2702": "ao2702"})
    raw = WH6RawSnapshot(
        captured_at="2026-12-23T10:00:05+08:00",
        process=_fake_proc(),
        account_hwnd=2001,
        account_window_minimized=False,
        current_contract="ao2702",
        funds={"equity": Decimal("1000000"), "available": Decimal("850000"), "risk_ratio": Decimal("0.15")},
        positions=positions_rows,
        orders=orders_rows,
        trades=trades_rows,
        positions_complete=positions_complete,
        orders_complete=orders_complete,
        trades_complete=trades_complete,
    )
    return bridge._build_account_snapshot(raw, orders_filter_mode="ALL")


class TestBatch3Wh6IncompleteTables(unittest.TestCase):
    # ------------------------------------------------------------------
    # C1 (baseline) & C3: 2411/2412 missing or empty required headers
    # ------------------------------------------------------------------
    def test_c1_2411_blank_offset_cell_marks_orders_unavailable_and_does_not_cancel(self) -> None:
        uia = _FakeUIA()
        table_el = _build_fake_table_el(
            ["合同号", "合约", "买卖", "开平", "委托量", "已成交", "状态"],
            [["ORD-CLOSE-1", "ao2702", "卖", "", "1", "0", "全挂"]],
        )
        raw_orders, complete = _extract_table(uia, table_el, expected_item_count=1, table_label="2411")
        self.assertTrue(complete)
        acct = _wh6_snapshot_from_rows(
            positions_rows=[{"合约": "ao2702", "方向": "多", "总仓": "1", "今仓": "1", "昨仓": "0", "可用": "1"}],
            orders_rows=raw_orders,
            orders_complete=complete,
        )
        self.assertFalse(acct.extra["orders_complete"])
        self.assertIsNone(acct.orders)

        self._assert_core_does_not_cancel_close_order(acct)

    def test_c3_2411_missing_or_empty_offset_header_marks_orders_unavailable_and_does_not_cancel(self) -> None:
        uia = _FakeUIA()
        cases = [
            (
                "deleted_offset_header",
                ["合同号", "合约", "买卖", "委托量", "已成交", "状态"],
                [["ORD-CLOSE-1", "ao2702", "卖", "1", "0", "全挂"]],
            ),
            (
                "empty_offset_header_with_close_today_value",
                ["合同号", "合约", "买卖", "", "委托量", "已成交", "状态"],
                [["ORD-CLOSE-1", "ao2702", "卖", "平今", "1", "0", "全挂"]],
            ),
        ]
        for label, headers, data_rows in cases:
            with self.subTest(case=label):
                table_el = _build_fake_table_el(headers, data_rows)
                raw_orders, complete = _extract_table(uia, table_el, expected_item_count=1, table_label="2411")
                self.assertTrue(complete)
                acct = _wh6_snapshot_from_rows(
                    positions_rows=[
                        {"合约": "ao2702", "方向": "多", "总仓": "1", "今仓": "1", "昨仓": "0", "可用": "1"}
                    ],
                    orders_rows=raw_orders,
                    orders_complete=complete,
                )
                self.assertFalse(acct.extra["orders_complete"], f"{label} must mark orders_complete=False")
                self.assertIsNone(acct.orders, f"{label} must yield orders=None, never fabricate OPEN")
                self._assert_core_does_not_cancel_close_order(acct)

    def test_c3_2411_and_2412_missing_any_required_column_returns_none(self) -> None:
        # 2411 orders missing side, offset, or quantity
        order_missing_cases = [
            ("missing_side", [{"合同号": "O1", "合约": "ao2702", "开平": "平今", "委托量": "1", "状态": "全挂"}]),
            ("missing_offset", [{"合同号": "O1", "合约": "ao2702", "买卖": "卖", "委托量": "1", "状态": "全挂"}]),
            ("missing_qty", [{"合同号": "O1", "合约": "ao2702", "买卖": "卖", "开平": "平今", "状态": "全挂"}]),
        ]
        for label, rows in order_missing_cases:
            with self.subTest(table="2411", case=label):
                self.assertIsNone(normalize_wh6_orders(rows, reverse_map={"ao2702": "SHFE.ao2702"}))

        # 2412 trades missing side, offset, or quantity
        trade_missing_cases = [
            ("missing_side", [{"合同号": "O1", "合约": "ao2702", "开平": "平今", "成交量": "1", "成交价": "2657"}]),
            ("missing_offset", [{"合同号": "O1", "合约": "ao2702", "买卖": "卖", "成交量": "1", "成交价": "2657"}]),
            ("missing_qty", [{"合同号": "O1", "合约": "ao2702", "买卖": "卖", "开平": "平今", "成交价": "2657"}]),
        ]
        for label, rows in trade_missing_cases:
            with self.subTest(table="2412", case=label):
                self.assertIsNone(normalize_wh6_trades(rows, reverse_map={"ao2702": "SHFE.ao2702"}))

        # derive_trades_from_wh6_orders must also skip rows lacking side/offset rather than fabricating
        bad_derived = derive_trades_from_wh6_orders(
            [{"合同号": "O1", "合约": "ao2702", "已成交": "1", "成交价": "2657"}],
            reverse_map={"ao2702": "SHFE.ao2702"},
        )
        self.assertEqual(bad_derived, [])

    def _assert_core_does_not_cancel_close_order(self, acct) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mock_bridge = MockBridge(auto_fill=True)
            mock_bridge.connect()
            cancel_calls: list[str] = []
            orig_cancel = mock_bridge.cancel_order

            def _spy_cancel(oid: str, **kwargs):
                cancel_calls.append(oid)
                return orig_cancel(oid, **kwargs)

            mock_bridge.cancel_order = _spy_cancel  # type: ignore[method-assign]
            feed = InMemoryAuxMarketFeedClient()
            spec = default_symbol_spec() | {
                "contract_id": "SHFE.ao2702",
                "wh6_code": "ao2702",
                "tick_size": "1",
                "multiplier": "20",
                "open_offset": "20",
                "stop_offset": "15",
                "profit_offset": "40",
            }
            runner = MultiSymbolRunner(
                symbols=[spec],
                settings=default_trade_settings(),
                bridge=mock_bridge,
                market_feed=feed,
                state_path=Path(tmp) / "state.json",
            )
            dt = datetime(2026, 12, 23, 10, 0, 5, tzinfo=_BJ)
            feed.inject_snapshot(
                _make_quote_snap("SHFE.ao2702", dt, last="2660", high="2675", low="2655", open_px="2665")
            )
            with patch.object(mock_bridge, "get_account", return_value=acct):
                runner.step(now=dt)
            self.assertEqual(cancel_calls, [], "Incomplete 2411 orders must never trigger unmatched OPEN auto-cancel")

    # ------------------------------------------------------------------
    # C2: 2410 total_qty > 0 with empty today_qty and no yesterday column
    # ------------------------------------------------------------------
    def test_c2_2410_unknown_today_yesterday_split_marks_positions_unavailable_and_blocks_adoption(self) -> None:
        # Unknown split: total=1, 今仓="", no 昨仓 column -> must return None (NOT today=1, yesterday=0)
        raw_unknown_empty = [{"合约": "ao2702", "方向": "多", "总仓": "1", "今仓": "", "可用": "1", "开仓均价": "2675"}]
        raw_unknown_absent = [{"合约": "ao2702", "方向": "多", "总仓": "1", "可用": "1", "开仓均价": "2675"}]
        self.assertIsNone(normalize_wh6_positions(raw_unknown_empty, reverse_map={"ao2702": "SHFE.ao2702"}))
        self.assertIsNone(normalize_wh6_positions(raw_unknown_absent, reverse_map={"ao2702": "SHFE.ao2702"}))

        # Control 1: 今仓="0" (no 昨仓 column) -> unambiguous yesterday=1, today=0
        pos_yest = normalize_wh6_positions(
            [{"合约": "ao2702", "方向": "多", "总仓": "1", "今仓": "0", "可用": "1", "开仓均价": "2675"}],
            reverse_map={"ao2702": "SHFE.ao2702"},
        )
        self.assertIsNotNone(pos_yest)
        assert pos_yest is not None
        self.assertEqual(pos_yest[0].today_qty, 0)
        self.assertEqual(pos_yest[0].yesterday_qty, 1)

        # Control 2: 今仓="1" (no 昨仓 column) -> unambiguous today=1, yesterday=0
        pos_today = normalize_wh6_positions(
            [{"合约": "ao2702", "方向": "多", "总仓": "1", "今仓": "1", "可用": "1", "开仓均价": "2675"}],
            reverse_map={"ao2702": "SHFE.ao2702"},
        )
        self.assertIsNotNone(pos_today)
        assert pos_today is not None
        self.assertEqual(pos_today[0].today_qty, 1)
        self.assertEqual(pos_today[0].yesterday_qty, 0)

        # End-to-end Core check: unknown split snapshot must neither adopt nor force-close
        acct_unknown = _wh6_snapshot_from_rows(
            positions_rows=raw_unknown_empty,
            orders_rows=[],
            positions_complete=True,
            orders_complete=True,
        )
        self.assertFalse(acct_unknown.extra["positions_complete"])
        self.assertIsNone(acct_unknown.positions)

        with tempfile.TemporaryDirectory() as tmp:
            mock_bridge = MockBridge(auto_fill=True)
            mock_bridge.connect()
            feed = InMemoryAuxMarketFeedClient()
            spec = default_symbol_spec() | {
                "contract_id": "SHFE.ao2702",
                "wh6_code": "ao2702",
                "tick_size": "1",
                "multiplier": "20",
                "open_offset": "20",
                "stop_offset": "15",
                "profit_offset": "40",
            }
            runner = MultiSymbolRunner(
                symbols=[spec],
                settings=default_trade_settings(),
                bridge=mock_bridge,
                market_feed=feed,
                state_path=Path(tmp) / "state.json",
            )
            dt = datetime(2026, 12, 23, 10, 0, 5, tzinfo=_BJ)
            feed.inject_snapshot(
                _make_quote_snap("SHFE.ao2702", dt, last="2676", high="2677", low="2655", open_px="2675")
            )
            with patch.object(mock_bridge, "get_account", return_value=acct_unknown):
                runner.step(now=dt)
            self.assertIsNone(
                runner.state_by_symbol["SHFE.ao2702"].get("position"),
                "Unknown today/yesterday split must not trigger adoption",
            )
            self.assertEqual(
                mock_bridge.submitted_intents,
                [],
                "Unknown today/yesterday split must not trigger orders or convergence close",
            )


if __name__ == "__main__":
    unittest.main()
