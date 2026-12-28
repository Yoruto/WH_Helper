"""Offline unit tests for WH6Bridge normalization and contract mapping."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from bridges.wh6 import (
    WH6Bridge,
    intent_to_wh6_action,
    map_wh6_order_status,
    normalize_wh6_orders,
    normalize_wh6_positions,
    normalize_wh6_trades,
)
from contracts import OrderStatus, TradingBridge


class WH6BridgeMappingTests(unittest.TestCase):
    def test_protocol_conformance_and_contract_mapping(self) -> None:
        bridge = WH6Bridge(
            dry_run=True,
            contract_map={"CFFEX.IF2612": "IF2612", "SHFE.ru2701": "ru2701"},
        )
        self.assertIsInstance(bridge, TradingBridge)
        self.assertEqual(bridge.to_wh6_contract("CFFEX.IF2612"), "IF2612")
        self.assertEqual(bridge.to_wh6_contract("DCE.y2701"), "y2701")
        self.assertEqual(bridge.to_canonical_contract("IF2612"), "CFFEX.IF2612")
        self.assertEqual(bridge.to_canonical_contract("y2701"), "DCE.y2701")
        self.assertEqual(bridge.to_canonical_contract("ZZZ999"), "ZZZ999")

    def test_status_and_action_mapping(self) -> None:
        self.assertEqual(map_wh6_order_status("全成"), OrderStatus.FILLED)
        self.assertEqual(map_wh6_order_status("部成"), OrderStatus.PARTIAL)
        self.assertEqual(map_wh6_order_status("全撤"), OrderStatus.CANCELED)
        self.assertEqual(map_wh6_order_status("已撤"), OrderStatus.CANCELED)
        self.assertEqual(map_wh6_order_status("废单"), OrderStatus.REJECTED)
        self.assertEqual(map_wh6_order_status("已报"), OrderStatus.SUBMITTED)
        self.assertEqual(map_wh6_order_status("未知状态"), OrderStatus.UNKNOWN)

        self.assertEqual(intent_to_wh6_action("BUY", "OPEN"), "BUY_OPEN")
        self.assertEqual(intent_to_wh6_action("SELL", "OPEN"), "SELL_OPEN")
        self.assertEqual(intent_to_wh6_action("SELL", "CLOSE"), "SELL_CLOSE")
        self.assertEqual(intent_to_wh6_action("BUY", "CLOSE_TODAY"), "BUY_CLOSE")

    def test_normalize_positions_orders_trades(self) -> None:
        rev = {"IF2612": "CFFEX.IF2612"}
        positions = normalize_wh6_positions(
            [{"合约": "IF2612", "方向": "多", "总仓": "3", "今仓": "2", "昨仓": "1", "开仓均价": "3,980.2"}],
            reverse_map=rev,
        )
        self.assertIsNotNone(positions)
        assert positions is not None
        self.assertEqual(positions[0].contract, "CFFEX.IF2612")
        self.assertEqual(positions[0].direction, "LONG")
        self.assertEqual(positions[0].today_qty, 2)
        self.assertEqual(positions[0].yesterday_qty, 1)
        self.assertEqual(positions[0].total_qty, 3)
        self.assertEqual(positions[0].avg_price, Decimal("3980.2"))

        orders = normalize_wh6_orders(
            [
                {
                    "合同号": "10023",
                    "合约": "IF2612",
                    "买卖": "买",
                    "开平": "开",
                    "委托数量": "2",
                    "成交数量": "1",
                    "委托价格": "3980.0",
                    "状态": "部成",
                    "委托时间": "09:35:00",
                }
            ],
            reverse_map=rev,
        )
        assert orders is not None
        self.assertEqual(orders[0].order_id, "10023")
        self.assertEqual(orders[0].contract, "CFFEX.IF2612")
        self.assertEqual(orders[0].side, "BUY")
        self.assertEqual(orders[0].offset, "OPEN")
        self.assertEqual(orders[0].status, OrderStatus.PARTIAL)

        trades = normalize_wh6_trades(
            [
                {
                    "成交号": "T888",
                    "合同号": "10023",
                    "合约": "IF2612",
                    "买卖": "买",
                    "开平": "开",
                    "成交手数": "1",
                    "成交价格": "3980.0",
                    "成交时间": "09:35:01",
                }
            ],
            reverse_map=rev,
        )
        assert trades is not None
        self.assertEqual(trades[0].trade_id, "T888")
        self.assertEqual(trades[0].contract, "CFFEX.IF2612")
        self.assertEqual(trades[0].quantity, 1)

    def test_normalize_wh6_live_2412_trade_columns_and_filter_menu_parser(self) -> None:
        from bridges.wh6.reader import parse_orders_filter_menu_items

        rev = {"al2702": "SHFE.al2702"}
        live_rows = [
            {
                "时间": "23:46:08",
                "品种": "沪铝",
                "合约": "al2702",
                "买卖": "买",
                "开平": "开",
                "成交价": "19165",
                "成交量": "1",
                "流水": "",
                "平仓盈亏(逐笔)": "",
                "平仓盈亏(盯市)": "",
                "手续费": "3.00",
                "投保": "投机",
                "合同号": "2L3S264537",
                "主场号": "C1432900",
            },
            {
                "时间": "23:46:09",
                "品种": "沪铝",
                "合约": "al2702",
                "买卖": "买",
                "开平": "开",
                "成交价": "19165.5",
                "成交量": "2",
                "流水": "",
                "平仓盈亏(逐笔)": "",
                "平仓盈亏(盯市)": "",
                "手续费": "6.00",
                "投保": "投机",
                "合同号": "2L3S264537",
                "主场号": "C1432910",
            },
        ]
        trades = normalize_wh6_trades(live_rows, reverse_map=rev)
        assert trades is not None
        self.assertEqual(len(trades), 2)
        self.assertEqual([t.trade_id for t in trades], ["C1432900", "C1432910"])
        self.assertEqual([t.order_id for t in trades], ["2L3S264537", "2L3S264537"])
        self.assertEqual([t.quantity for t in trades], [1, 2])
        self.assertEqual([t.price for t in trades], [Decimal("19165"), Decimal("19165.5")])
        self.assertEqual(trades[0].contract, "SHFE.al2702")

        self.assertEqual(
            parse_orders_filter_menu_items([("显示全部", True), ("显示可撤", False), ("显示已撤", False)]),
            "ALL",
        )
        self.assertEqual(
            parse_orders_filter_menu_items([("显示全部", False), ("显示可撤", True), ("显示已撤", False)]),
            "CANCELABLE",
        )
        self.assertEqual(
            parse_orders_filter_menu_items([("显示全部", False), ("显示可撤", False), ("显示已撤", True)]),
            "CANCELED",
        )
        self.assertIsNone(parse_orders_filter_menu_items([("刷新", False), ("导出文件", False)]))

    def test_bridge_serializes_concurrent_ui_operations(self) -> None:
        import threading
        import time
        from unittest.mock import patch

        bridge = WH6Bridge(dry_run=True)
        active = 0
        max_concurrent = 0
        guard = threading.Lock()

        def _fake_read_raw():
            nonlocal active, max_concurrent
            with guard:
                active += 1
                max_concurrent = max(max_concurrent, active)
            time.sleep(0.03)
            with guard:
                active -= 1
            raise RuntimeError("stop")

        with patch.object(bridge, "_read_raw_account", side_effect=_fake_read_raw):

            def _worker():
                try:
                    bridge.get_account()
                except RuntimeError:
                    pass

            threads = [threading.Thread(target=_worker) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

        self.assertEqual(max_concurrent, 1)

        entered = threading.Event()
        release = threading.Event()

        def _hold():
            entered.set()
            release.wait(timeout=1.0)

        t_hold = threading.Thread(target=lambda: bridge.run_serialized(_hold))
        t_hold.start()
        self.assertTrue(entered.wait(timeout=1.0))
        self.assertIsNone(bridge.try_get_account(timeout=0.01))
        release.set()
        t_hold.join()

    def test_try_get_account_cold_cache_does_not_self_deadlock(self) -> None:
        import threading
        from unittest.mock import patch
        from bridges.wh6.bridge import WH6AccountSnapshot, WH6ProcessInfo

        bridge = WH6Bridge()
        bridge._last_snapshot = None
        bridge._last_snapshot_mono = 0.0
        bridge._lock_wait_timeout = 1.0
        read_threads: list[int] = []

        def _fake_read_raw() -> WH6AccountSnapshot:
            read_threads.append(threading.get_ident())
            return WH6AccountSnapshot(
                captured_at="2026-12-28T10:00:00+08:00",
                process=WH6ProcessInfo(
                    pid=1234,
                    exe_path="D:\\wh6模拟版\\mytrader_wh.exe",
                    main_hwnd=1,
                    wh6_version="6.8.964",
                    masked_account="151*****896",
                    caption="wh6 － Ver6.8.964 文华模拟 - 151*****896",
                ),
                funds={"equity": "100000", "available": "100000", "margin": "0", "risk_ratio": "0"},
                account_hwnd=2,
                account_window_minimized=False,
                current_contract="y2705",
                positions=[],
                orders=[],
                trades=[],
                positions_complete=True,
                orders_complete=True,
                trades_complete=True,
            )

        caller_tid = threading.get_ident()
        try:
            with patch.object(bridge, "_read_raw_account", side_effect=_fake_read_raw):
                snap = bridge.try_get_account(timeout=0.5, max_cache_age=0.0)
            self.assertIsNotNone(snap)
            self.assertEqual(len(read_threads), 1)
            # Must execute on the STA actor thread (not deadlocked against caller holding _ui_lock).
            self.assertNotEqual(read_threads[0], caller_tid)
        finally:
            bridge.disconnect(timeout=1.0)


if __name__ == "__main__":
    unittest.main()
