"""Regression tests for v0.3.1 Batches 1-4 (execution boundary, isolation, C1 filter switch, C2/C3/D/E/F)."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from bridges.mock import MockBridge
from bridges.wh6.confirm_parser import build_order_baseline
from contracts import (
    ExecutionResult,
    InstanceLock,
    Order,
    OrderIntent,
    OrderStatus,
    build_lock_identity,
    load_app_config,
    resolve_bridge_state_path,
    save_trade_config,
)
from strategy_core.market.ctp_market import _prefer_console_python
from strategy_core.runtime import default_trade_settings, run_once
from strategy_core.runtime.context_helpers import _roll_day_if_needed
from strategy_core.runtime.order_dispatch import _submit_order_with_boundary
from strategy_core.scheduling.sessions import trading_session_segment
from strategy_core.state import default_symbol_state, reconcile_symbol_state

_BJ = timezone(timedelta(hours=8))
_DAY = "2026-12-22"
_CID = "SHFE.ru2705"
_SPEC = {
    "contract_id": _CID,
    "wh6_code": "ru2705",
    "name": "橡胶",
    "tick_size": "5",
    "multiplier": "10",
    "open_offset": "160",
    "stop_offset": "40",
    "profit_offset": "145",
    "half_close_ratio": "0.4",
    "order_volume": 1,
    "enabled": True,
}
_TRADE = default_trade_settings() | {
    "no_open_after_open": False,
    "close_before_seconds": 90,
    "min_days_to_expiry": 5,
    "max_net_loss_stops": 2,
    "max_consecutive_loss_stops": 2,
    "consecutive_loss_stop_enabled": True,
}


def _quote(dt: datetime, *, last: str = "20020", ask: str = "20020") -> SimpleNamespace:
    return SimpleNamespace(
        contract_id=_CID,
        source_time_utc=dt.isoformat(),
        last=last,
        bid1="20015",
        ask1=ask,
        day_high="20070",
        day_low="19860",
        tick_size="5",
        lower_limit="18695",
        upper_limit="21510",
        open="20020",
    )


class Batch1ExecutionBoundaryTests(unittest.TestCase):
    def test_cross_lunch_break_segment_blocks_stale_intent(self) -> None:
        self.assertEqual(trading_session_segment(_CID, datetime(2026, 12, 22, 11, 29, 59, tzinfo=_BJ)), "DAY_2")
        self.assertEqual(trading_session_segment(_CID, datetime(2026, 12, 22, 13, 30, 1, tzinfo=_BJ)), "DAY_3")

        t_before_lunch = datetime(2026, 12, 22, 11, 29, 59, tzinfo=_BJ)
        t_after_lunch = datetime(2026, 12, 22, 13, 30, 1, tzinfo=_BJ)
        cur_clock = [t_before_lunch]

        class _DelayedBridge(MockBridge):
            def submit_order(self, intent, *, before_send_boundary=None, check_execution_allowed=None):
                cur_clock[0] = t_after_lunch
                if check_execution_allowed is not None:
                    allowed, reason = check_execution_allowed()
                    if not allowed:
                        return ExecutionResult(
                            ok=False,
                            status=OrderStatus.REJECTED,
                            reason=f"INTENT_EXPIRED:{reason}",
                            contract=intent.contract,
                            client_order_id=intent.client_order_id,
                            raw_details={
                                "error_code": "E_INTENT_EXPIRED",
                                "definitely_not_sent": True,
                                "send_possible": False,
                            },
                        )
                return super().submit_order(intent)

        bridge = _DelayedBridge(auto_fill=False)
        bridge.connect()
        state = default_symbol_state()
        out, res = run_once(
            state=state,
            snapshot=_quote(t_before_lunch),
            account=bridge.get_account(),
            frame={"wall_time": t_before_lunch.isoformat()},
            spec=_SPEC,
            settings=_TRADE,
            bridge=bridge,
            clock=lambda: cur_clock[0],
        )
        self.assertIsNotNone(res)
        assert res is not None
        self.assertIn("SESSION_SEGMENT_CHANGED", res.reason)
        self.assertFalse(bridge.submitted_intents)
        self.assertEqual(state.get("target_count", 0), 0)
        self.assertEqual(state.get("consecutive_rejects", 0), 0)
        self.assertIsNone(state.get("last_order_ms"))
        self.assertEqual(out["decision"]["reason"], "NORMAL_ENTRY")

    def test_real_broker_rejection_still_increments_consecutive_rejects(self) -> None:
        class _BrokerRejectBridge(MockBridge):
            def submit_order(self, intent, *, before_send_boundary=None, check_execution_allowed=None):
                return ExecutionResult(
                    ok=False,
                    status=OrderStatus.REJECTED,
                    reason="PRE_SEND_REJECTED:资金不足",
                    contract=intent.contract,
                    client_order_id=intent.client_order_id,
                    # Matches real WH6Executor (executor.py:1496): S07 clicked and popup rejected -> send_possible=True.
                    raw_details={"definitely_not_sent": True, "send_possible": True},
                )

        bridge = _BrokerRejectBridge(auto_fill=False)
        bridge.connect()
        state = default_symbol_state()
        t = datetime(2026, 12, 22, 10, 0, 1, tzinfo=_BJ)
        run_once(
            state=state,
            snapshot=_quote(t),
            account=bridge.get_account(),
            frame={"wall_time": t.isoformat()},
            spec=_SPEC,
            settings=_TRADE,
            bridge=bridge,
            clock=lambda: t,
        )
        self.assertEqual(state.get("consecutive_rejects", 0), 1)


class Batch2IsolationAndLockTests(unittest.TestCase):
    def test_state_path_isolation_both_directions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            wh6_cfg = {"bridge": "wh6", "state_file": ".local/custom-wh6/state.json"}
            mock_cfg = {"bridge": "mock", "state_file": ".local/custom-mock/state.json"}

            self.assertNotEqual(
                resolve_bridge_state_path(wh6_cfg, "mock", base=base),
                resolve_bridge_state_path(wh6_cfg, "wh6", base=base),
            )
            self.assertNotEqual(
                resolve_bridge_state_path(mock_cfg, "wh6", base=base),
                resolve_bridge_state_path(mock_cfg, "mock", base=base),
            )
            self.assertEqual(
                resolve_bridge_state_path(mock_cfg, "mock", base=base),
                (base / ".local/custom-mock/state.json").resolve(),
            )

    def test_lock_identity_matches_with_or_without_app_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_file = root / ".local" / "wh6-bridge" / "state.json"
            id_with_root = build_lock_identity(state_file, app_root_dir=root)
            id_without_root = build_lock_identity(state_file)
            self.assertEqual(id_with_root.key, id_without_root.key)
            self.assertEqual(id_with_root.mutex_name, id_without_root.mutex_name)
            self.assertEqual(id_with_root.meta_path, id_without_root.meta_path)
            with InstanceLock(state_file, app_root_dir=root):
                self.assertEqual(InstanceLock(state_file).identity.key, id_with_root.key)


class Batch3FilterSwitchBaselineAndReconcileTests(unittest.TestCase):
    def test_c1_ensure_orders_filter_all_rejects_foreign_menu_and_clicks_verified_all(self) -> None:
        import ctypes
        from bridges.wh6 import reader

        # 1) Foreign menu (different PID) -> never clicks and never sends VK_ESCAPE
        with (
            patch.object(reader, "_open_orders_context_menu", return_value=(None, 5001)),
            patch.object(reader, "_dismiss_verified_menu") as mock_dismiss,
        ):
            mode, switched = reader.ensure_orders_filter_all(100, acct_hwnd=200, expected_pid=5001)
            self.assertIsNone(mode)
            self.assertFalse(switched)
            mock_dismiss.assert_not_called()

        # 2) Verified WH6 2411 menu currently CANCELED -> clicks unique '显示全部' inside menu bounds and re-probes ALL
        entries = [(0, "撤单", False), (1, "显示全部", False), (2, "显示可撤", False), (3, "显示已撤", True)]

        def _fake_get_rect(_hwnd, _hmenu, idx, rect_ref):
            rect = rect_ref._obj
            if idx == 1:
                rect.left, rect.top, rect.right, rect.bottom = 110, 130, 220, 150
                return 1
            return 0

        fake_user32 = MagicMock()
        fake_user32.GetMenuItemRect.side_effect = _fake_get_rect
        with (
            patch.object(reader, "_open_orders_context_menu", return_value=(999, 5001)),
            patch.object(reader, "_read_popup_menu_entries", return_value=(777, entries)),
            patch.object(reader.win32gui, "GetWindowRect", return_value=(100, 100, 260, 260)),
            patch.object(reader, "_is_point_owned_by_pid", return_value=True),
            patch.object(ctypes, "windll", SimpleNamespace(user32=fake_user32)),
            patch.object(reader.win32api, "SetCursorPos") as mock_pos,
            patch.object(reader.win32api, "mouse_event") as mock_click,
            patch.object(reader, "probe_orders_filter_mode", return_value="ALL") as mock_reprobe,
            patch.object(reader.time, "sleep"),
        ):
            mode, switched = reader.ensure_orders_filter_all(100, acct_hwnd=200, expected_pid=5001)
            self.assertEqual(mode, "ALL")
            self.assertTrue(switched)
            mock_pos.assert_called_once_with((165, 140))
            self.assertEqual(mock_click.call_count, 2)
            mock_reprobe.assert_called_once_with(100, acct_hwnd=200, expected_pid=5001)

    def test_c1_wh6_bridge_get_full_orders_account_rereads_after_switch(self) -> None:
        from bridges.wh6.bridge import WH6Bridge
        from bridges.wh6.guard import WH6ProcessInfo
        from bridges.wh6.reader import AccountSnapshot as WH6RawSnapshot

        bridge = WH6Bridge(pid=5001, auto_start_watchdog=False)
        proc = WH6ProcessInfo(
            pid=5001,
            exe_path="mytrader_wh.exe",
            main_hwnd=10,
            caption="文华财经 模拟",
            wh6_version="6.7",
            masked_account="sim***1",
        )
        raw_filtered = WH6RawSnapshot(
            captured_at="2026-12-22T10:00:00+08:00",
            process=proc,
            funds={"equity": "100000", "available": "80000", "risk_ratio": "0.2"},
            account_hwnd=200,
            account_window_minimized=False,
            current_contract="ru2705",
            positions=[],
            orders=[],
            trades=[],
            positions_complete=True,
            orders_complete=True,
            trades_complete=True,
            orders_hwnd=2411,
        )
        raw_full = replace(
            raw_filtered,
            captured_at="2026-12-22T10:00:01+08:00",
            orders=[{"合同号": "O-LATE", "合约": "ru2705", "买卖": "买", "开平": "开", "委托量": "1", "状态": "已报"}],
        )
        reads = [raw_filtered, raw_full]
        with (
            patch.object(bridge, "_read_raw_account", side_effect=reads) as mock_read,
            patch("bridges.wh6.reader.ensure_orders_filter_all", return_value=("ALL", True)) as mock_switch,
        ):
            snap = bridge.get_full_orders_account(ensure_all=True)
            self.assertEqual(mock_read.call_count, 2)
            mock_switch.assert_called_once()
            self.assertEqual(snap.extra["orders_filter_mode"], "ALL")
            self.assertEqual(len(snap.orders or []), 1)
            self.assertEqual((snap.orders or [])[0].order_id, "O-LATE")

    def test_c2_baseline_unassigned_counts_end_to_end(self) -> None:
        raw_orders = [
            {"合同号": "", "合约": "ru2705", "买卖": "买", "开平": "开", "委托量": "1", "状态": "已发"},
        ]
        baseline = build_order_baseline(raw_orders)
        # Simulate WH6Bridge enriching the raw baseline with normalized baseline_empty_order_count
        baseline["baseline_empty_order_count"] = baseline["unassigned_counts"].get("RU2705|买|开|1", 0)
        self.assertEqual(baseline["baseline_empty_order_count"], 1)

        class _UnknownBridge(MockBridge):
            def submit_order(self, intent, *, before_send_boundary=None, check_execution_allowed=None):
                if before_send_boundary is not None:
                    before_send_boundary(baseline)
                return ExecutionResult(
                    ok=False,
                    status=OrderStatus.UNKNOWN,
                    reason="UNKNOWN_SUBMIT",
                    contract=intent.contract,
                    client_order_id=intent.client_order_id,
                    raw_details={"send_possible": True},
                )

        bridge = _UnknownBridge(auto_fill=False)
        bridge.connect()
        st = default_symbol_state()
        intent = OrderIntent(_CID, "BUY", "OPEN", 1, price_type="LIMIT", price="20020", client_order_id="cid-c2")
        _submit_order_with_boundary(
            state=st,
            intent=intent,
            account=bridge.get_account(),
            bridge=bridge,
            trading_day=_DAY,
        )
        self.assertEqual(st["pending_order"]["baseline_empty_order_count"], 1)
        st["pending_order"]["submitted_at"] = 1000.0

        # Snapshot with only the 1 pre-existing unassigned row -> no new unnumbered row, eligible for absence confirm
        unnumbered_old = Order("", _CID, "BUY", "OPEN", 1, 0, OrderStatus.SUBMITTED)
        snap_same = replace(
            bridge.get_account(),
            orders=[unnumbered_old],
            extra={
                "orders_complete": True,
                "positions_complete": True,
                "trades_complete": False,
                "captured_mono": 10.0,
            },
        )
        reconcile_symbol_state(st, _CID, snap_same, trading_day=_DAY, now_ts=1020.0)
        self.assertEqual(st["pending_order"]["ttl_absent_confirm_count"], 1)

        # Snapshot with 2 unassigned rows -> 1 new unnumbered row blocks absence confirmation and resets count
        snap_new = replace(
            snap_same,
            orders=[unnumbered_old, unnumbered_old],
            extra={
                "orders_complete": True,
                "positions_complete": True,
                "trades_complete": False,
                "captured_mono": 13.0,
            },
        )
        warns = reconcile_symbol_state(st, _CID, snap_new, trading_day=_DAY, now_ts=1023.0)
        self.assertTrue(any("PENDING_UNNUMBERED_VISIBLE" in w for w in warns))
        self.assertEqual(st["pending_order"]["ttl_absent_confirm_count"], 0)


class Batch4ExpiryConfigAndMaintenanceTests(unittest.TestCase):
    def test_roll_day_clears_expiry_days_checked(self) -> None:
        st = default_symbol_state()
        st["trading_day"] = "2026-12-22"
        st["expiry_days_checked"] = 6
        _roll_day_if_needed(st, "2026-12-23", allow_reset=True, is_live_roll=False)
        self.assertIsNone(st["expiry_days_checked"])

    def test_mixed_config_second_write_failure_rolls_back_atomically(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            trade_file = root / "trade.json"
            rt_file = root / "runtime.json"
            trade_file.write_text(json.dumps({"max_daily_orders": 200, "close_before_seconds": 90}), encoding="utf-8")
            rt_file.write_text(
                json.dumps({"trade_file": "trade.json", "trade": {"max_daily_orders": 80}}),
                encoding="utf-8",
            )
            loaded = load_app_config(rt_file)
            self.assertEqual(loaded.config["trade"]["max_daily_orders"], 80)

            from contracts import paths as paths_mod

            orig_write = paths_mod._atomic_write_json
            calls = {"n": 0}

            def _fail_second(path: Path, payload):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise OSError("disk full on second file")
                return orig_write(path, payload)

            with patch.object(paths_mod, "_atomic_write_json", side_effect=_fail_second):
                with self.assertRaises(OSError):
                    save_trade_config(loaded, {"max_daily_orders": 20, "close_before_seconds": 45})

            self.assertEqual(loaded.config["trade"]["max_daily_orders"], 80)
            reloaded = load_app_config(rt_file)
            self.assertEqual(reloaded.config["trade"]["max_daily_orders"], 80)
            self.assertEqual(reloaded.config["trade"]["close_before_seconds"], 90)

    def test_prefer_console_python_switches_when_sibling_exists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pyw = root / "pythonw.exe"
            pyw.write_text("", encoding="utf-8")
            # Without sibling python.exe, stays pythonw.exe
            self.assertEqual(_prefer_console_python(str(pyw)), str(pyw))
            # With sibling python.exe, switches to python.exe
            py = root / "python.exe"
            py.write_text("", encoding="utf-8")
            self.assertEqual(_prefer_console_python(str(pyw)), str(py))


if __name__ == "__main__":
    unittest.main()
