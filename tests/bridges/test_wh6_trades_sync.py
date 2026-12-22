"""Offline unit tests for Phase 2: on-demand 2412 trades sync, broker PnL summary, and login-0-equity guard."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from bridges.wh6.bridge import WH6Bridge
from bridges.wh6.guard import WH6ProcessInfo
from bridges.wh6.reader import AccountSnapshot as WH6RawSnapshot
from contracts import AccountSnapshot, Trade, summarize_broker_trade_pnl
from workbench.services.account_service import AccountService
from workbench.view_state import derive_funds_strip


def _fake_proc() -> WH6ProcessInfo:
    return WH6ProcessInfo(
        pid=8888,
        exe_path=r"C:\sim\mytrader_wh.exe",
        main_hwnd=1001,
        wh6_version="6.8.964",
        masked_account="131*****959",
        caption="文华财经wh6(模拟版) 131*****959",
    )


class BrokerTradePnlSummaryTests(unittest.TestCase):
    def test_empty_and_open_only_and_dedup_and_missing_close_pnl(self) -> None:
        # 1) Empty verified 2412 table
        empty = summarize_broker_trade_pnl([])
        self.assertTrue(empty["available"])
        self.assertEqual(empty["trade_count"], 0)
        self.assertEqual(empty["close_profit_by_trade"], "0")
        self.assertEqual(empty["commission"], "0")
        self.assertEqual(empty["net_realized_pnl"], "0")
        self.assertEqual(empty["missing_close_pnl_count"], 0)

        # 2) Open-only fills have empty close PnL naturally -> MUST NOT flag missing_close_pnl_count
        open_only = summarize_broker_trade_pnl(
            [
                Trade(
                    trade_id="M1",
                    order_id="O1",
                    contract="SHFE.ru2705",
                    side="BUY",
                    offset="OPEN",
                    quantity=1,
                    price=Decimal("20100"),
                    close_profit_by_trade=None,
                    close_profit_by_mark=None,
                    commission=Decimal("3.5"),
                )
            ]
        )
        self.assertEqual(open_only["trade_count"], 1)
        self.assertEqual(open_only["close_trade_count"], 0)
        self.assertEqual(open_only["missing_close_pnl_count"], 0)
        self.assertEqual(open_only["close_profit_by_trade"], "0")
        self.assertEqual(open_only["commission"], "3.5")
        self.assertEqual(open_only["net_realized_pnl"], "-3.5")

        # 3) Deduplicate by stable trade_id (主场号) and aggregate split fills
        mixed = summarize_broker_trade_pnl(
            [
                Trade(
                    trade_id="M1",
                    order_id="O1",
                    contract="SHFE.ru2705",
                    side="BUY",
                    offset="OPEN",
                    quantity=2,
                    price=Decimal("20100"),
                    commission=Decimal("6.00"),
                ),
                Trade(
                    trade_id="M2",
                    order_id="O2",
                    contract="SHFE.ru2705",
                    side="SELL",
                    offset="CLOSE_TODAY",
                    quantity=1,
                    price=Decimal("20150"),
                    close_profit_by_trade=Decimal("500"),
                    close_profit_by_mark=Decimal("480"),
                    commission=Decimal("3.00"),
                ),
                # Duplicate trade_id M2 must be deduplicated
                Trade(
                    trade_id="M2",
                    order_id="O2",
                    contract="SHFE.ru2705",
                    side="SELL",
                    offset="CLOSE_TODAY",
                    quantity=1,
                    price=Decimal("20150"),
                    close_profit_by_trade=Decimal("500"),
                    close_profit_by_mark=Decimal("480"),
                    commission=Decimal("3.00"),
                ),
                Trade(
                    trade_id="M3",
                    order_id="O2",
                    contract="SHFE.ru2705",
                    side="SELL",
                    offset="CLOSE_TODAY",
                    quantity=1,
                    price=Decimal("20140"),
                    close_profit_by_trade=Decimal("400"),
                    close_profit_by_mark=Decimal("380"),
                    commission=Decimal("3.00"),
                ),
            ]
        )
        self.assertEqual(mixed["trade_count"], 3)
        self.assertEqual(mixed["close_trade_count"], 2)
        self.assertEqual(mixed["close_profit_by_trade"], "900")
        self.assertEqual(mixed["close_profit_by_mark"], "860")
        self.assertEqual(mixed["commission"], "12")
        self.assertEqual(mixed["net_realized_pnl"], "888")

        # 4) Closing fill missing close_profit_by_trade -> stays None (never pretends 0)
        missing = summarize_broker_trade_pnl(
            [
                Trade(
                    trade_id="M4",
                    order_id="O3",
                    contract="SHFE.ru2705",
                    side="SELL",
                    offset="CLOSE",
                    quantity=1,
                    price=Decimal("20120"),
                    close_profit_by_trade=None,
                    commission=Decimal("3"),
                )
            ]
        )
        self.assertEqual(missing["missing_close_pnl_count"], 1)
        self.assertIsNone(missing["close_profit_by_trade"])
        self.assertIsNone(missing["net_realized_pnl"])


class WH6OnDemandTradesSyncTests(unittest.TestCase):
    def test_get_full_account_with_trades_respects_cooldown_and_caches_summary(self) -> None:
        bridge = WH6Bridge(dry_run=True, auto_start_watchdog=False, contract_map={"SHFE.ru2705": "ru2705"})
        calls: list[bool] = []

        def _fake_read_raw(*, include_trades: bool = False) -> WH6RawSnapshot:
            calls.append(include_trades)
            trades_rows = (
                [
                    {
                        "时间": "10:05:00",
                        "合约": "ru2705",
                        "买卖": "卖",
                        "开平": "平今",
                        "成交价": "20150",
                        "成交量": "1",
                        "平仓盈亏(逐笔)": "500",
                        "平仓盈亏(盯市)": "500",
                        "手续费": "3",
                        "合同号": "O2",
                        "主场号": "M2",
                    }
                ]
                if include_trades
                else None
            )
            return WH6RawSnapshot(
                captured_at="2026-12-22T10:05:05+08:00",
                process=_fake_proc(),
                account_hwnd=2001,
                account_window_minimized=False,
                current_contract="ru2705",
                funds={"equity": Decimal("100000"), "available": Decimal("100000"), "risk_ratio": Decimal("0")},
                positions=[],
                orders=[],
                trades=trades_rows,
                positions_complete=True,
                orders_complete=True,
                trades_complete=include_trades,
            )

        with patch.object(bridge, "_read_raw_account", side_effect=_fake_read_raw):
            s1 = bridge.get_full_account_with_trades(force=False, min_interval_seconds=30.0)
            self.assertEqual(calls, [True])
            self.assertTrue(s1.extra["trades_complete"])
            self.assertEqual(s1.extra["broker_pnl_summary"]["close_profit_by_trade"], "500")
            self.assertEqual(s1.extra["broker_pnl_summary"]["commission"], "3")

            # Second immediate call within cooldown falls back to non-switching get_account()
            s2 = bridge.get_full_account_with_trades(force=False, min_interval_seconds=30.0)
            self.assertEqual(calls, [True, False])
            self.assertFalse(s2.extra["trades_complete"])
            self.assertIsNone(s2.extra["broker_pnl_summary"])
            # Last-synced summary stays available for UI without forging trades_complete=True
            self.assertEqual(s2.extra["last_broker_pnl_summary"]["close_profit_by_trade"], "500")

            # View state renders real PnL and commission cleanly
            strip = derive_funds_strip(s2)
            self.assertIn("平盈: 500", strip.margin_text)
            self.assertIn("手续费: 3", strip.margin_text)

            # Force=True bypasses cooldown
            s3 = bridge.get_full_account_with_trades(force=True, min_interval_seconds=30.0)
            self.assertEqual(calls, [True, False, True])
            self.assertTrue(s3.extra["trades_complete"])

    def test_login_zero_equity_transient_with_held_margin_marks_funds_settling(self) -> None:
        bridge = WH6Bridge(dry_run=True, auto_start_watchdog=False, contract_map={"SHFE.ru2705": "ru2705"})
        raw_settling = WH6RawSnapshot(
            captured_at="2026-12-22T19:45:20+08:00",
            process=_fake_proc(),
            account_hwnd=2001,
            account_window_minimized=False,
            current_contract="ru2705",
            funds={"equity": Decimal("0"), "available": Decimal("0"), "risk_ratio": Decimal("0")},
            positions=[{"合约": "ru2705", "方向": "多", "总仓": "1", "可用": "1", "今仓": "0", "保证金": "18,059"}],
            orders=[],
            trades=None,
            positions_complete=True,
            orders_complete=True,
            trades_complete=False,
        )
        snap = bridge._build_account_snapshot(raw_settling, orders_filter_mode=None)
        self.assertTrue(snap.extra["funds_settling"])
        self.assertIsNone(snap.equity)
        self.assertIsNone(snap.available)
        self.assertIsNone(snap.risk_ratio)

    def test_account_service_blocking_check_uses_on_demand_trades_sync(self) -> None:
        bridge = WH6Bridge(dry_run=True, auto_start_watchdog=False)
        called: list[bool] = []
        fake_snap = AccountSnapshot(
            captured_at="2026-12-22T10:00:00+08:00",
            equity=Decimal("100000"),
            available=Decimal("100000"),
            risk_ratio=Decimal("0"),
            positions=[],
            orders=[],
            trades=[],
            extra={"positions_complete": True, "orders_complete": True, "trades_complete": True},
        )
        bridge._process = _fake_proc()

        def _fake_trades_sync(*, force: bool = False, min_interval_seconds=None):
            del min_interval_seconds
            called.append(force)
            return fake_snap

        svc = AccountService(bridge, custom_bridge=True)
        with (
            patch.object(bridge, "get_full_account_with_trades", side_effect=_fake_trades_sync),
            patch.object(bridge, "check_account_connection", wraps=bridge.check_account_connection),
        ):
            out = svc.check_account_connection(attempt_connect=False, blocking=True)
        self.assertEqual(called, [False])
        self.assertIs(out.snapshot, fake_snap)


if __name__ == "__main__":
    unittest.main()
