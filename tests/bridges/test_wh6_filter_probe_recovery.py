"""Unit tests for WH6 2411 filter probe occlusion/focus guard and atomic 2411/2412 sync."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import MagicMock, patch

from bridges.wh6 import reader
from bridges.wh6.bridge import WH6Bridge
from bridges.wh6.guard import WH6ProcessInfo
from bridges.wh6.reader import AccountSnapshot as WH6AccountSnapshot

_BEIJING = timezone(timedelta(hours=8))


def _raw_snap(
    *,
    pid: int = 1234,
    orders_hwnd: int = 2411,
    positions_complete: bool = True,
    orders_complete: bool = True,
    trades_complete: bool = False,
    trades: list[dict[str, str]] | None = None,
) -> WH6AccountSnapshot:
    proc = WH6ProcessInfo(
        pid=pid,
        exe_path="C:\\wh6\\mytrader_wh.exe",
        main_hwnd=100,
        caption="文华模拟 - 151*****896",
        wh6_version="6.8.964",
        masked_account="151*****896",
    )
    return WH6AccountSnapshot(
        captured_at=datetime(2026, 12, 27, 14, 15, 0, tzinfo=_BEIJING).isoformat(),
        process=proc,
        funds={"权益": "903153", "可用资金": "897389", "风险度": "0.0064"},
        account_hwnd=200,
        account_window_minimized=False,
        current_contract="ao2702",
        positions=[],
        orders=[],
        trades=trades,
        positions_complete=positions_complete,
        orders_complete=orders_complete,
        trades_complete=trades_complete,
        orders_hwnd=orders_hwnd,
        positions_lvm_count=0,
    )


class TestWH6FilterProbeRecovery(unittest.TestCase):
    def test_open_orders_menu_aborts_without_right_click_when_occluded(self) -> None:
        with (
            patch.object(reader.win32gui, "IsWindow", return_value=True),
            patch.object(reader.win32gui, "IsWindowVisible", return_value=True),
            patch.object(reader.win32process, "GetWindowThreadProcessId", return_value=(11, 2222)),
            patch.object(reader.win32gui, "GetWindowRect", return_value=(100, 100, 500, 400)),
            patch.object(reader, "restore_and_focus"),
            patch.object(reader.win32gui, "GetForegroundWindow", return_value=999),
            patch.object(reader, "_is_point_owned_by_pid", return_value=False),
            patch.object(reader.win32api, "mouse_event") as mock_mouse,
            patch.object(reader.win32api, "SetCursorPos") as mock_cursor,
            patch.object(reader.time, "sleep"),
        ):
            menu_hwnd, owner_pid = reader._open_orders_context_menu(2411, acct_hwnd=200, expected_pid=2222)
        self.assertIsNone(menu_hwnd)
        self.assertIsNone(owner_pid)
        self.assertEqual(reader.get_last_filter_probe_reason(), "OCCLUDED")
        mock_mouse.assert_not_called()
        mock_cursor.assert_not_called()

    def test_open_orders_menu_aborts_when_foreground_blocked(self) -> None:
        def _fake_pid(hwnd: int):
            return (11, 2222) if hwnd in {2411, 200} else (99, 8888)

        with (
            patch.object(reader.win32gui, "IsWindow", return_value=True),
            patch.object(reader.win32gui, "IsWindowVisible", return_value=True),
            patch.object(reader.win32process, "GetWindowThreadProcessId", side_effect=_fake_pid),
            patch.object(reader.win32gui, "GetWindowRect", return_value=(100, 100, 500, 400)),
            patch.object(reader, "restore_and_focus"),
            patch.object(reader.win32gui, "GetForegroundWindow", return_value=777),
            patch.object(reader.win32api, "mouse_event") as mock_mouse,
            patch.object(reader.time, "sleep"),
        ):
            menu_hwnd, owner_pid = reader._open_orders_context_menu(2411, acct_hwnd=200, expected_pid=2222)
        self.assertIsNone(menu_hwnd)
        self.assertIsNone(owner_pid)
        self.assertEqual(reader.get_last_filter_probe_reason(), "FOREGROUND_BLOCKED")
        mock_mouse.assert_not_called()

    def test_bridge_urgent_probe_uses_short_backoff_and_records_reason(self) -> None:
        bridge = WH6Bridge(auto_start_watchdog=False, auto_relaunch_enabled=False)

        def _fake_probe(*_args, **_kwargs):
            reader._set_filter_probe_reason("OCCLUDED")
            return None, False

        with (
            patch("bridges.wh6.reader.ensure_orders_filter_all", side_effect=_fake_probe),
            patch("bridges.wh6.bridge.time.monotonic", return_value=100.0),
        ):
            mode, switched = bridge._probe_or_ensure_filter_locked(
                2411, acct_hwnd=200, expected_pid=1234, ensure_all=True, urgent=True
            )
        self.assertIsNone(mode)
        self.assertFalse(switched)
        self.assertEqual(bridge._last_filter_probe_reason, "OCCLUDED")
        self.assertAlmostEqual(bridge._filter_probe_next_retry_mono, 103.0, delta=0.1)

    def test_get_full_orders_account_preserves_trades_after_all_switch_reread(self) -> None:
        bridge = WH6Bridge(auto_start_watchdog=False, auto_relaunch_enabled=False)
        sample_trade = {
            "合约": "ao2702",
            "买卖": "卖",
            "开平": "平今",
            "成交量": "1",
            "成交价": "2614",
            "成交号": "T-100",
            "合同号": "O-100",
            "时间": "2026-12-27 14:15:00",
        }
        bridge._read_raw_account = MagicMock(  # type: ignore[method-assign]
            side_effect=[
                _raw_snap(trades_complete=True, trades=[sample_trade]),
                _raw_snap(trades_complete=False, trades=None),
            ]
        )

        def _fake_ensure(*_args, **_kwargs):
            reader._set_filter_probe_reason("OK")
            return "ALL", True

        with patch("bridges.wh6.reader.ensure_orders_filter_all", side_effect=_fake_ensure):
            snap = bridge.get_full_orders_account(ensure_all=True, include_trades=True, urgent=True)

        self.assertEqual(bridge._read_raw_account.call_count, 2)
        self.assertEqual(snap.extra["orders_filter_mode"], "ALL")
        self.assertEqual(snap.extra["filter_probe_reason"], "OK")
        self.assertTrue(snap.extra["trades_complete"])
        self.assertIsNotNone(snap.trades)
        self.assertEqual(len(snap.trades or ()), 1)


if __name__ == "__main__":
    unittest.main()
