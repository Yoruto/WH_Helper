"""Targeted regression & acceptance tests for Round-2 fixes (FIX-01 .. FIX-07)."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bridges.wh6.bridge import WH6Bridge, map_wh6_order_status, normalize_wh6_orders
from bridges.wh6.executor import ExecutionResult as WH6ExecResult, WH6Executor
from bridges.wh6.guard import WH6ProcessInfo
from bridges.wh6.reader import AccountSnapshot as WH6RawSnapshot
from contracts import OrderStatus


def _fake_proc(pid: int = 1001, masked_account: str = "1234****78") -> WH6ProcessInfo:
    return WH6ProcessInfo(
        pid=pid,
        exe_path=r"D:\wh6模拟版\mytrader_wh.exe",
        main_hwnd=1000 + pid,
        wh6_version="6.8.964",
        masked_account=masked_account,
        caption=f"文华财经wh6(模拟版) {masked_account}",
    )


def _raw_snap(orders: list[dict[str, str]], pid: int = 1001) -> WH6RawSnapshot:
    return WH6RawSnapshot(
        captured_at="2026-12-18T10:00:00+08:00",
        process=_fake_proc(pid),
        account_hwnd=2000,
        account_window_minimized=False,
        current_contract="rb2701",
        funds={},
        positions=[],
        orders=orders,
        trades=[],
    )


class Fix04UnifiedOrderStatusParsingTests(unittest.TestCase):
    """FIX-04: Unified WH6 order status & filled-quantity parsing across Executor and Bridge."""

    def test_status_table_exact_mappings_and_synthetic_guards(self) -> None:
        cases = [
            ("未成交", OrderStatus.SUBMITTED),
            ("已报", OrderStatus.SUBMITTED),
            ("排队中", OrderStatus.SUBMITTED),
            ("待报", OrderStatus.SUBMITTED),
            ("部成", OrderStatus.PARTIAL),
            ("部分成交", OrderStatus.PARTIAL),
            ("全成", OrderStatus.FILLED),
            ("全部成交", OrderStatus.FILLED),
            ("全撤", OrderStatus.CANCELED),
            ("已撤", OrderStatus.CANCELED),
            ("已撤单", OrderStatus.CANCELED),
            ("部成已撤", OrderStatus.CANCELED),
            ("部成部撤", OrderStatus.CANCELED),
            ("废单", OrderStatus.REJECTED),
            ("已拒绝", OrderStatus.REJECTED),
            ("", OrderStatus.UNKNOWN),
            (None, OrderStatus.UNKNOWN),
            ("未知状态", OrderStatus.UNKNOWN),
            ("撤单中", OrderStatus.UNKNOWN),
            ("尚未成交", OrderStatus.UNKNOWN),
            ("ORDER:未成交:10088", OrderStatus.SUBMITTED),
            ("ORDER:全成:10088", OrderStatus.FILLED),
            ("ORDER:撤单中:10088", OrderStatus.UNKNOWN),
            ("UNKNOWN_TIMEOUT", OrderStatus.UNKNOWN),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(map_wh6_order_status(raw), expected)

    def test_filled_qty_parsing_distinguishes_zero_missing_and_invalid(self) -> None:
        self.assertEqual(WH6Executor._parse_row_filled_qty({"已成交": "0"}), 0)
        self.assertEqual(WH6Executor._parse_row_filled_qty({"已成交": "1"}), 1)
        self.assertEqual(WH6Executor._parse_row_filled_qty({"成交手数": "3"}), 3)
        self.assertEqual(WH6Executor._parse_row_filled_qty({"已成": "2"}), 2)
        self.assertIsNone(WH6Executor._parse_row_filled_qty({"状态": "未成交"}))
        self.assertIsNone(WH6Executor._parse_row_filled_qty({"已成交": ""}))
        self.assertIsNone(WH6Executor._parse_row_filled_qty({"已成交": "1/3"}))
        self.assertIsNone(WH6Executor._parse_row_filled_qty({"已成交": "N/A"}))

        orders = normalize_wh6_orders(
            [
                {
                    "合同号": "O-1",
                    "合约": "rb2701",
                    "买卖": "买",
                    "开平": "开",
                    "委托数量": "3",
                    "已成交": "1/3",
                    "状态": "部成",
                },
                {
                    "合同号": "O-2",
                    "合约": "rb2701",
                    "买卖": "买",
                    "开平": "开",
                    "委托数量": "3",
                    "成交手数": "2",
                    "状态": "部成已撤",
                },
            ]
        )
        assert orders is not None
        self.assertEqual(orders[0].filled_quantity, 0)
        self.assertEqual(orders[0].status, OrderStatus.PARTIAL)
        self.assertEqual(orders[1].filled_quantity, 2)
        self.assertEqual(orders[1].status, OrderStatus.CANCELED)

    def test_executor_reconcile_cancel_does_not_misclassify_unfilled_or_canceling(self) -> None:
        executor = WH6Executor(pid=1001)

        # Non-terminal / unknown statuses must keep polling until timeout -> CANCEL_REQUESTED
        for status_text, expected_qty in [
            ("未成交", 0),
            ("已报", 0),
            ("排队中", 0),
            ("部成", 1),
            ("部分成交", 1),
            ("撤单中", 0),
            ("未知状态", None),
            ("", None),
        ]:
            with self.subTest(status=status_text):
                row = {"合同号": "C-1", "状态": status_text}
                if expected_qty is not None:
                    row["已成交"] = str(expected_qty)
                snap = _raw_snap([row])
                with (
                    patch("bridges.wh6.executor.collect_dialogs", return_value=[]),
                    patch("bridges.wh6.executor.read_account_snapshot", return_value=snap),
                    patch("bridges.wh6.executor.time.sleep"),
                    patch("bridges.wh6.executor.time.monotonic", side_effect=[0.0, 0.2, 2.0]),
                ):
                    res = executor._reconcile_cancel_status(
                        1001, 2000, "C-1", texts=[], dry_run=False, timeout=1.0
                    )
                self.assertFalse(res.ok)
                self.assertEqual(res.reason, "CANCEL_REQUESTED")
                self.assertEqual(res.filled_quantity, expected_qty)

        # Terminal statuses must terminate immediately with accurate semantics
        for status_text, qty_str, exp_ok, exp_reason_prefix, exp_qty in [
            ("全成", "3", False, "FILLED:", 3),
            ("全部成交", "", False, "FILLED:", None),
            ("全撤", "0", True, "CANCELED", 0),
            ("已撤", "0", True, "CANCELED", 0),
            ("已撤单", "0", True, "CANCELED", 0),
            ("部成已撤", "1", True, "CANCELED", 1),
            ("部成部撤", "2", True, "CANCELED", 2),
            ("废单", "0", False, "CANCEL_REJECTED:", 0),
            ("已拒绝", "0", False, "CANCEL_REJECTED:", 0),
        ]:
            with self.subTest(terminal_status=status_text):
                row = {"合同号": "C-2", "状态": status_text}
                if qty_str:
                    row["已成交"] = qty_str
                snap = _raw_snap([row])
                with (
                    patch("bridges.wh6.executor.collect_dialogs", return_value=[]),
                    patch("bridges.wh6.executor.read_account_snapshot", return_value=snap),
                    patch("bridges.wh6.executor.time.sleep"),
                ):
                    res = executor._reconcile_cancel_status(
                        1001, 2000, "C-2", texts=[], dry_run=False, timeout=1.0
                    )
                self.assertEqual(res.ok, exp_ok)
                self.assertTrue(res.reason.startswith(exp_reason_prefix), res.reason)
                self.assertEqual(res.filled_quantity, exp_qty)

    def test_executor_cancel_no_dialog_branch_uses_unified_status(self) -> None:
        executor = WH6Executor(pid=1001)
        for status_text in ("未成交", "撤单中"):
            with self.subTest(no_dialog_status=status_text):
                snap = _raw_snap([{"合同号": "C-9", "状态": status_text, "已成交": "0"}])
                with (
                    patch.object(executor, "_prepare", return_value=(1001, 2000, snap)),
                    patch("bridges.wh6.executor._select_list_row", return_value=True),
                    patch("bridges.wh6.executor._find_child_by_aid", return_value=5555),
                    patch("bridges.wh6.executor._click_hwnd"),
                    patch("bridges.wh6.executor.collect_dialogs", return_value=[]),
                    patch("bridges.wh6.executor.read_account_snapshot", return_value=snap),
                    patch("bridges.wh6.executor.time.sleep"),
                    patch("bridges.wh6.executor.time.monotonic", side_effect=[0.0, 3.0]),
                ):
                    res = executor._cancel_order_locked("C-9", dry_run=False)
                self.assertFalse(res.ok)
                self.assertNotEqual(res.reason, "CANCELED")
                self.assertFalse(res.reason.startswith("FILLED"))

    def test_bridge_cancel_status_does_not_assume_submitted_when_unreadable(self) -> None:
        status, cancel_state = WH6Bridge._map_cancel_status(
            WH6ExecResult(
                ok=False,
                dry_run=False,
                reason="CANCEL_REQUESTED",
                dialog_texts=[],
                reconciled_status=None,
                filled_quantity=None,
            )
        )
        self.assertEqual(status, OrderStatus.UNKNOWN)
        self.assertEqual(cancel_state, "CANCEL_REQUESTED")


if __name__ == "__main__":
    unittest.main()
