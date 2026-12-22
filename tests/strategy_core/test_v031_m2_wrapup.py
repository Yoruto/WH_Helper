"""Unit tests for v0.3.1 M2 wrap-up (shared calendar loader, CLI locks, config diagnostics, probe cooldown)."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from bridges.wh6.bridge import WH6Bridge
from contracts import InstanceLock
from strategy_core.runtime.config_diagnostics import diagnose_config_combinations
from strategy_core.scheduling import load_trading_calendar as core_load_calendar


def _load_cli_module():
    cli_path = Path(__file__).resolve().parents[2] / "scripts" / "run_wh6_sim.py"
    spec = importlib.util.spec_from_file_location("run_wh6_sim_mod", cli_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class V031M2WrapupTests(unittest.TestCase):
    def test_calendar_loader_shared_between_core_and_engine_controller(self) -> None:
        from workbench.services.engine_controller import load_trading_calendar as ctrl_load_calendar

        self.assertIs(core_load_calendar, ctrl_load_calendar)
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "runtime.json"
            cal_none, diag_none, failed_none = core_load_calendar({}, cfg_path)
            self.assertIsNone(cal_none)
            self.assertFalse(failed_none)
            self.assertIn("未配置", diag_none)

            cal_miss, _diag_miss, failed_miss = core_load_calendar({"calendar_file": "missing.json"}, cfg_path)
            self.assertIsNotNone(cal_miss)
            self.assertTrue(failed_miss)
            assert cal_miss is not None
            self.assertFalse(cal_miss.is_complete)

    def test_diagnose_config_combinations_covers_r23_r24_r27(self) -> None:
        trade = {
            "no_open_after_open": True,
            "no_open_after_open_minutes": "5",
            "chase_window_minutes": "1",
            "month_stop_days": 4,
            "min_days_to_expiry": 5,
            "max_quote_age_seconds": "0",
        }
        symbols = [
            {"contract_id": "SHFE.ru2705", "order_volume": 1},
            {"contract_id": "SHFE.rb2705", "order_volume": 0, "expiry_date": "2027-05-15"},
        ]
        diags = diagnose_config_combinations(trade, symbols, calendar=None, calendar_load_failed=False)
        by_code = {d["code"]: d for d in diags}
        self.assertIn("CONTINUATION_WINDOW_UNREACHABLE", by_code)
        self.assertIn("TRADING_CALENDAR_COVERAGE_INCOMPLETE", by_code)
        self.assertIn("未配置", by_code["TRADING_CALENDAR_COVERAGE_INCOMPLETE"]["message"])
        self.assertIn("EXPIRY_DATA_MISSING", by_code)
        self.assertEqual(by_code["EXPIRY_DATA_MISSING"]["contracts"], ["SHFE.ru2705"])
        self.assertIn("QUOTE_AGE_LIMIT_DISABLED", by_code)
        self.assertIn("FIXED_LOT_RISK_RATIO_SCOPE", by_code)
        self.assertEqual(by_code["FIXED_LOT_RISK_RATIO_SCOPE"]["contracts"], ["SHFE.ru2705"])

        # Configured-but-failed calendar reports distinct message
        diags_fail = diagnose_config_combinations(trade, symbols, calendar=None, calendar_load_failed=True)
        cal_fail = next(d for d in diags_fail if d["code"] == "TRADING_CALENDAR_COVERAGE_INCOMPLETE")
        self.assertIn("加载失败", cal_fail["message"])

    def test_wh6_filter_mode_probe_respects_cooldown_and_resets_on_disconnect(self) -> None:
        bridge = WH6Bridge(pid=1234, auto_start_watchdog=False)
        calls = 0

        def _fake_probe(orders_hwnd: int, *, acct_hwnd: int | None = None) -> str:
            nonlocal calls
            calls += 1
            return "CANCELABLE"

        with patch("bridges.wh6.reader.probe_orders_filter_mode", side_effect=_fake_probe):
            m1 = bridge.refresh_orders_filter_mode(100, acct_hwnd=200)
            m2 = bridge.refresh_orders_filter_mode(100, acct_hwnd=200)
            self.assertEqual(m1, "CANCELABLE")
            self.assertEqual(m2, "CANCELABLE")
            self.assertEqual(calls, 1)  # cooled down on immediate repeat

        self.assertTrue(bridge.disconnect())
        self.assertIsNone(bridge._cached_orders_filter_mode)

        with patch("bridges.wh6.reader.probe_orders_filter_mode", return_value="ALL") as mock_probe:
            m3 = bridge.refresh_orders_filter_mode(100, acct_hwnd=200)
            self.assertEqual(m3, "ALL")
            mock_probe.assert_called_once()

    def test_cli_blocks_second_instance_and_releases_lock_on_connect_error(self) -> None:
        cli = _load_cli_module()
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "mock_state.json"
            cfg_path = Path(tmp) / "runtime.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "bridge": "mock",
                        "state_file": str(state_path),
                        "trade": {"max_daily_orders": 20},
                        "symbols": [
                            {
                                "contract_id": "SHFE.ru2705",
                                "tick_size": "5",
                                "multiplier": "10",
                                "open_offset": "160",
                                "stop_offset": "40",
                                "profit_offset": "145",
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            # 1) Pre-hold lock -> CLI exits 3 BEFORE creating bridge
            holder = InstanceLock(state_path)
            holder.acquire()
            try:
                with patch.object(cli, "create_bridge") as mock_create:
                    rc = cli.main(["--config", str(cfg_path), "--bridge", "mock", "--seconds", "0.1"])
                self.assertEqual(rc, 3)
                mock_create.assert_not_called()
            finally:
                holder.release()

            # 2) connect() raises -> lock is released cleanly so next acquire succeeds
            class _FailingBridge:
                def connect(self):
                    raise RuntimeError("boom")

                def disconnect(self):
                    return True

            with patch.object(cli, "create_bridge", return_value=_FailingBridge()):
                with self.assertRaises(RuntimeError):
                    cli.main(["--config", str(cfg_path), "--bridge", "mock", "--seconds", "0.1"])
            verify_lock = InstanceLock(state_path)
            verify_lock.acquire()
            verify_lock.release()

    def test_cli_defaults_to_dry_run_and_requires_live_sim_flag(self) -> None:
        cli = _load_cli_module()
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "mock_state.json"
            cfg_path = Path(tmp) / "runtime.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "bridge": "mock",
                        "state_file": str(state_path),
                        "trade": {"max_daily_orders": 20},
                        "symbols": [
                            {
                                "contract_id": "SHFE.ru2705",
                                "tick_size": "5",
                                "multiplier": "10",
                                "open_offset": "160",
                                "stop_offset": "40",
                                "profit_offset": "145",
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            seen_dry_run: list[bool] = []

            class _StopBridge:
                def connect(self):
                    raise RuntimeError("stop-after-create")

                def disconnect(self):
                    return True

            def _fake_create(*_args, **kwargs):
                seen_dry_run.append(bool(kwargs.get("dry_run")))
                return _StopBridge()

            with patch.object(cli, "create_bridge", side_effect=_fake_create):
                with self.assertRaises(RuntimeError):
                    cli.main(["--config", str(cfg_path), "--bridge", "mock", "--seconds", "0.1"])
                with self.assertRaises(RuntimeError):
                    cli.main(["--config", str(cfg_path), "--bridge", "mock", "--live-sim", "--seconds", "0.1"])

            self.assertEqual(seen_dry_run, [True, False])


if __name__ == "__main__":
    unittest.main()
