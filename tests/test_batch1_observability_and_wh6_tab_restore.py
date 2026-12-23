"""Regression tests for Batch 1: observability (day_stop logging, bundle summary, WARNING_CODES) and WH6 2410 auto-restore."""

from __future__ import annotations

from decimal import Decimal
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bridges.wh6.bridge import WH6Bridge
from bridges.wh6.guard import WH6ProcessInfo
from bridges.wh6.reader import AccountSnapshot as WH6RawSnapshot, read_account_snapshot
from strategy_core.state import StateStore, default_symbol_state
from workbench.reasons import format_warning_text
from workbench.services.diagnostics_bundle import export_diagnostics_bundle


def _fake_proc() -> WH6ProcessInfo:
    return WH6ProcessInfo(
        pid=1234,
        exe_path=r"C:\sim\mytrader_wh.exe",
        main_hwnd=1001,
        wh6_version="6.8.964",
        masked_account="151*****896",
        caption="文华财经wh6(模拟版) 权益:100000 可用:100000 风险度:0%",
    )


class Batch1ObservabilityTests(unittest.TestCase):
    def test_all_newly_classified_warnings_never_fall_back_to_w999(self) -> None:
        samples = [
            ("POSITIONS_UNAVAILABLE", "[W123]"),
            ("ORDER_ID_IDENTITY_CONFLICT:O1:SHFE.ag2702:BUY:OPEN", "[W124]"),
            ("ORDERS_FILTER_NOT_ALL:UNPROBED", "[W125]"),
            ("PENDING_UNNUMBERED_VISIBLE:cid1:1", "[W126]"),
            ("PENDING_TERMINAL_FILL_UNKNOWN:O2", "[W127]"),
            ("CLOSE_RESERVATION_UNKNOWN:O3", "[W128]"),
            ("PENDING_TERMINAL_BY_TRADES:O4:5", "[I106]"),
            ("PENDING_PARTIAL_BY_TRADES:O5:2/5", "[I107]"),
        ]
        for raw, expected_code in samples:
            disp, tip = format_warning_text("SHFE.ag2702", raw)
            self.assertIn(expected_code, disp, msg=f"{raw} -> {disp}")
            self.assertNotIn("[W999]", disp, msg=f"{raw} fell back to W999")
            self.assertIn(raw, tip)

    def test_w101_untracked_pos_wording_accurately_reflects_convergence_contract(self) -> None:
        disp_open, _ = format_warning_text("SHFE.ag2702", "UNTRACKED_POS:SHFE.ag2702:1", is_market_closed=False)
        self.assertIn("[W101]", disp_open)
        self.assertIn("自动收敛平仓", disp_open)
        self.assertIn("停止时不自动处理", disp_open)
        self.assertIn("交易终端核对处理", disp_open)

    def test_diagnostics_bundle_includes_day_stop_details_and_symbol_summaries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = root / ".local" / "wh6-bridge" / "state.json"
            store = StateStore(state_path)
            st_y = default_symbol_state()
            st_y.update(
                trading_day="2026-12-23",
                day_stop=True,
                day_stop_reason="FIRST_MINUTE_JUMP_DAY_STOP",
                last_signal_bar="2026-12-23 09:00",
                opening_observation_start="2026-12-23T09:00:00+08:00",
            )
            st_ao = default_symbol_state()
            st_ao.update(
                trading_day="2026-12-23",
                day_stop=True,
                day_stop_reason="净亏达12点",
                net_loss="12",
                stop_streak=2,
                target_count=4,
                daily_orders_count=8,
                startup_inferred_day="2026-12-23",
                startup_inferred_source="trades",
                position={
                    "direction": "SHORT",
                    "actual_qty": 3,
                    "target_max_qty": 3,
                    "theory": "2657",
                    "stop": "6",
                    "profit": "18",
                    "peak": "0",
                    "protected": False,
                    "half_stage": 0,
                    "exit_target": None,
                },
                close_plan={"status": "ACTIVE"},
                fills=[{"trade_key": "trd:15199998888:2026-12-23:C1"}],
            )
            store.save({"DCE.y2705": st_y, "SHFE.ao2702": st_ao})

            out_zip = root / "diag.zip"
            export_diagnostics_bundle(
                out_zip,
                base_dir=root,
                config={"bridge": "wh6"},
                state_file=state_path,
            )
            with zipfile.ZipFile(out_zip, "r") as zf:
                summary = json.loads(zf.read("state_summary.json").decode("utf-8"))
                self.assertEqual(summary["symbols_with_day_stop"], 2)
                self.assertEqual(
                    summary["day_stop_details"],
                    {
                        "DCE.y2705": "FIRST_MINUTE_JUMP_DAY_STOP",
                        "SHFE.ao2702": "净亏达12点",
                    },
                )
                ao_sum = summary["symbol_summaries"]["SHFE.ao2702"]
                self.assertEqual(ao_sum["net_loss"], "12")
                self.assertEqual(ao_sum["stop_streak"], 2)
                self.assertEqual(ao_sum["target_count"], 4)
                self.assertTrue(ao_sum["has_position"])
                self.assertEqual(ao_sum["position_direction"], "SHORT")
                self.assertEqual(ao_sum["position_actual_qty"], 3)
                self.assertEqual(ao_sum["close_plan_status"], "ACTIVE")
                self.assertEqual(ao_sum["fill_count"], 1)
                self.assertNotIn("15199998888", json.dumps(summary, ensure_ascii=False))

    def test_workbench_logs_day_stop_transition_once_to_runtime_log(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6.QtWidgets import QApplication
            from workbench import StrategyWorkbench
        except ImportError:
            self.skipTest("PySide6 is not installed")
            return

        from bridges.mock import MockBridge

        _app = QApplication.instance() or QApplication([])
        cfg_path = Path(__file__).resolve().parents[1] / "config" / "runtime.json"
        win = StrategyWorkbench(config_path=cfg_path, bridge=MockBridge())
        try:
            logged: list[str] = []
            with patch.object(win, "append_log", side_effect=logged.append):
                ev = {
                    "contract_id": "DCE.y2705",
                    "last": "8000",
                    "outcome": {"decision": {"reason": "DAY_STOP"}, "warnings": []},
                    "exec_result": None,
                    "strategy_state": {
                        "position": None,
                        "day_stop": True,
                        "day_stop_reason": "FIRST_MINUTE_JUMP_DAY_STOP",
                        "net_loss": "0",
                        "stop_streak": 0,
                        "target_count": 0,
                        "trading_day": "2026-12-23",
                    },
                }
                win._on_tick_events([ev])
                win._on_tick_events([ev])
            day_stop_logs = [line for line in logged if "触发当日停开" in line and "DCE.y2705" in line]
            self.assertEqual(len(day_stop_logs), 1, logged)
            self.assertIn("FIRST_MINUTE_JUMP_DAY_STOP", day_stop_logs[0])
        finally:
            win.close()


class Batch1WH6PositionsTabAutoRestoreTests(unittest.TestCase):
    def test_reader_auto_restores_positions_only_when_flag_enabled_and_stuck_on_trades(self) -> None:
        fake_root = type("FakeEl", (), {"CachedProcessId": 1234})()
        fake_client = type("FakeClient", (), {"ElementFromHandleBuildCache": lambda self, hwnd, cache: fake_root})()
        initial_stuck_on_trades = {
            "current_contract": "ag2702",
            "positions": None,
            "orders": [],
            "trades": [{"合约": "ag2702"}],
            "positions_complete": False,
            "orders_complete": True,
            "trades_complete": True,
            "orders_hwnd": 3001,
            "positions_lvm_count": None,
        }
        restored_positions = {
            "current_contract": "ag2702",
            "positions": [{"合约": "ag2702", "方向": "多", "总仓": "1"}],
            "orders": [],
            "trades": None,
            "positions_complete": True,
            "orders_complete": True,
            "trades_complete": False,
            "orders_hwnd": 3001,
            "positions_lvm_count": 1,
        }
        switch_calls: list[str] = []

        def _fake_switch(_uia, _client, _hwnd, _pid, target: str):
            switch_calls.append(target)
            return True, dict(restored_positions)

        with (
            patch("bridges.wh6.reader.verify_simulation_process", return_value=_fake_proc()),
            patch("bridges.wh6.reader.read_window_text", return_value=_fake_proc().caption),
            patch("bridges.wh6.reader.find_account_window", return_value=2001),
            patch("bridges.wh6.reader.win32gui.IsIconic", return_value=False),
            patch("bridges.wh6.reader._get_uia", return_value=(object(), fake_client)),
            patch("bridges.wh6.reader._build_cache_request", return_value=object()),
            patch("bridges.wh6.reader._walk_account_tree", side_effect=lambda *a, **kw: dict(initial_stuck_on_trades)),
            patch("bridges.wh6.reader._switch_upper_tab_bg", side_effect=_fake_switch),
        ):
            # Default (executor hot path): auto_restore_positions_tab=False -> ZERO tab switches
            snap_default = read_account_snapshot(1234, auto_recover_window=False)
            self.assertFalse(snap_default.positions_complete)
            self.assertEqual(switch_calls, [])

            # Polling path: auto_restore_positions_tab=True & stuck on 2412 -> switches to POSITIONS
            snap_restored = read_account_snapshot(
                1234,
                auto_recover_window=False,
                auto_restore_positions_tab=True,
            )
            self.assertTrue(snap_restored.positions_complete)
            self.assertEqual(len(snap_restored.positions or []), 1)
            self.assertEqual(switch_calls, ["POSITIONS"])

    def test_reader_does_not_switch_tabs_when_neither_positions_nor_trades_complete(self) -> None:
        fake_root = type("FakeEl", (), {"CachedProcessId": 1234})()
        fake_client = type("FakeClient", (), {"ElementFromHandleBuildCache": lambda self, hwnd, cache: fake_root})()
        blank_parsed = {
            "current_contract": None,
            "positions": None,
            "orders": None,
            "trades": None,
            "positions_complete": False,
            "orders_complete": False,
            "trades_complete": False,
            "orders_hwnd": None,
            "positions_lvm_count": None,
        }
        switch_calls: list[str] = []

        with (
            patch("bridges.wh6.reader.verify_simulation_process", return_value=_fake_proc()),
            patch("bridges.wh6.reader.read_window_text", return_value=_fake_proc().caption),
            patch("bridges.wh6.reader.find_account_window", return_value=2001),
            patch("bridges.wh6.reader.win32gui.IsIconic", return_value=False),
            patch("bridges.wh6.reader._get_uia", return_value=(object(), fake_client)),
            patch("bridges.wh6.reader._build_cache_request", return_value=object()),
            patch("bridges.wh6.reader._walk_account_tree", return_value=dict(blank_parsed)),
            patch(
                "bridges.wh6.reader._switch_upper_tab_bg",
                side_effect=lambda *a: switch_calls.append(a[-1]) or (False, None),
            ),
        ):
            snap = read_account_snapshot(1234, auto_recover_window=False, auto_restore_positions_tab=True)
            self.assertFalse(snap.positions_complete)
            self.assertEqual(switch_calls, [])

    def test_bridge_get_account_enforces_cooldown_after_tab_restore(self) -> None:
        bridge = WH6Bridge(dry_run=True, auto_start_watchdog=False, contract_map={"SHFE.ag2702": "ag2702"})
        bridge._pos_tab_restore_min_interval_seconds = 30.0
        seen_kwargs: list[dict] = []

        def _fake_read_snap(_pid, **kwargs) -> WH6RawSnapshot:
            seen_kwargs.append(dict(kwargs))
            return WH6RawSnapshot(
                captured_at="2026-12-23T09:06:08+08:00",
                process=_fake_proc(),
                account_hwnd=2001,
                account_window_minimized=False,
                current_contract="ag2702",
                funds={"equity": Decimal("100000"), "available": Decimal("100000"), "risk_ratio": Decimal("0")},
                positions=[],
                orders=[],
                trades=[],
                positions_complete=True,
                orders_complete=True,
                trades_complete=True,
            )

        with patch("bridges.wh6.bridge.read_account_snapshot", side_effect=_fake_read_snap):
            bridge.get_account()
            bridge.get_account()
        self.assertTrue(seen_kwargs[0].get("auto_restore_positions_tab"))
        self.assertNotIn("auto_restore_positions_tab", seen_kwargs[1])


if __name__ == "__main__":
    unittest.main()
