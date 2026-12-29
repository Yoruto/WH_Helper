"""Integration tests for StrategyWorkbench and CLI factory with MockBridge."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from bridges.mock import MockBridge
from workbench import create_bridge, extract_wh6_contract_map


class WorkbenchIntegrationTests(unittest.TestCase):
    def test_config_and_bridge_factory(self) -> None:
        from contracts import load_app_config

        cfg_path = Path(__file__).resolve().parents[2] / "config" / "runtime.json"
        cfg = load_app_config(cfg_path).config

        mapping = extract_wh6_contract_map(cfg)
        self.assertEqual(len(mapping), len(cfg["symbols"]))
        for sym in cfg["symbols"]:
            cid = sym["contract_id"]
            self.assertEqual(mapping[cid], sym.get("wh6_code") or cid.split(".")[-1])

        # Fixed fixture verifies CFFEX mapping independently of default symbols.json contents.
        fixture_map = extract_wh6_contract_map(
            {
                "symbols": [
                    {"contract_id": "CFFEX.IC2703", "wh6_code": "IC2703"},
                    {"contract_id": "CFFEX.IM2703", "wh6_code": "IM2703"},
                ]
            }
        )
        self.assertEqual(fixture_map["CFFEX.IC2703"], "IC2703")
        self.assertEqual(fixture_map["CFFEX.IM2703"], "IM2703")

        mock_bridge = create_bridge("mock", cfg, dry_run=True)
        self.assertIsInstance(mock_bridge, MockBridge)

    def test_workbench_renders_mock_bridge_offscreen(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6.QtWidgets import QApplication
            from workbench import StrategyWorkbench
        except ImportError:
            self.skipTest("PySide6 is not installed")
            return

        app = QApplication.instance() or QApplication([])
        bridge = MockBridge(auto_fill=True)
        bridge.seed_position("DCE.y2705", "LONG", today_qty=2, avg_price="8280.0")

        from contracts import load_app_config

        cfg_path = Path(__file__).resolve().parents[2] / "config" / "runtime.json"
        base_cfg = load_app_config(cfg_path).config
        import tempfile

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_cfg = Path(tmpdir) / "symbols_sim.json"
            tmp_cfg.write_text(json.dumps(base_cfg, ensure_ascii=False), encoding="utf-8")
            win = StrategyWorkbench(
                config_path=tmp_cfg,
                bridge=bridge,
                auto_refresh_ms=0,
            )
            try:
                launch_res = win.launch_terminal()
                self.assertIsNotNone(launch_res)
                assert launch_res is not None
                self.assertTrue(launch_res.connected)
                initial_count = len(base_cfg["symbols"])
                existing_ids = {s["contract_id"] for s in base_cfg["symbols"]}
                self.assertEqual(win.sym_table.rowCount(), initial_count)
                self.assertEqual(win.pos_table.rowCount(), 1)
                self.assertEqual(win.pos_table.item(0, 0).text(), "DCE.y2705")
                self.assertEqual(win.pos_table.item(0, 2).text(), "2")

                # Add candidate contracts (existing symbols rejected as duplicates) and sync watchlist
                candidates = [
                    ("黄金", "SHFE.au2702"),
                    ("棕榈油", "DCE.p2701"),
                    ("橡胶", "SHFE.ru2705"),
                    ("塑料", "DCE.l2701"),
                ]
                added = 0
                for name, cid in candidates:
                    ok = win.add_symbol(
                        {
                            "name": name,
                            "contract_id": cid,
                            "tick_size": "1",
                            "multiplier": "10",
                            "open_offset": "20",
                            "stop_offset": "10",
                            "profit_offset": "30",
                            "order_volume": 1,
                        }
                    )
                    if cid in existing_ids:
                        self.assertFalse(ok)
                    else:
                        self.assertTrue(ok)
                        added += 1
                expected_count = initial_count + added
                self.assertEqual(win.sym_table.rowCount(), expected_count)
                sync_res = win.sync_watchlist_to_bridge()
                self.assertIsNotNone(sync_res)
                assert sync_res is not None
                self.assertTrue(sync_res.ok)
                self.assertEqual(len(bridge.get_watchlist()), expected_count)
                self.assertIn("SHFE.au2702", bridge.get_watchlist())
                self.assertIn("DCE.p2701", bridge.get_watchlist())
                self.assertIn("DCE.l2701", bridge.get_watchlist())

                # Verify config persisted to disk (reload from tmp_cfg)
                reloaded = json.loads(tmp_cfg.read_text(encoding="utf-8"))
                reloaded_ids = [s["contract_id"] for s in reloaded["symbols"]]
                self.assertIn("SHFE.au2702", reloaded_ids)
                self.assertEqual(len(reloaded_ids), expected_count)

                # Removing a contract with open position soft-disables instead of deleting
                self.assertFalse(win.remove_symbol("DCE.y2705"))
                y_spec = next(s for s in win.config["symbols"] if s["contract_id"] == "DCE.y2705")
                self.assertFalse(y_spec["enabled"])

                # Removing a flat contract physically deletes and persists
                self.assertTrue(win.remove_symbol("DCE.l2701"))
                reloaded2 = json.loads(tmp_cfg.read_text(encoding="utf-8"))
                self.assertNotIn("DCE.l2701", [s["contract_id"] for s in reloaded2["symbols"]])

                # Engine running locks symbol mutations
                class _FakeRunningWorker:
                    def isRunning(self) -> bool:
                        return True

                win._worker = _FakeRunningWorker()  # type: ignore[assignment]
                self.assertFalse(
                    win.add_symbol(
                        {
                            "name": "白银",
                            "contract_id": "SHFE.ag2702",
                            "tick_size": "1",
                            "multiplier": "15",
                            "open_offset": "20",
                            "stop_offset": "10",
                            "profit_offset": "30",
                        }
                    )
                )
                self.assertIsNone(win.toggle_symbol_enabled("SHFE.au2702"))
                self.assertFalse(win.remove_symbol("SHFE.au2702"))
                win._worker = None
            finally:
                win.close()
                app.processEvents()

    def test_strategy_exposure_and_parameter_editing_offscreen(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6.QtWidgets import QApplication
            from workbench import StrategyWorkbench
        except ImportError:
            self.skipTest("PySide6 is not installed")
            return

        app = QApplication.instance() or QApplication([])
        bridge = MockBridge(auto_fill=True)
        from contracts import load_app_config

        cfg_path = Path(__file__).resolve().parents[2] / "config" / "runtime.json"
        base_cfg = load_app_config(cfg_path).config
        import tempfile

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_cfg = Path(tmpdir) / "symbols_sim.json"
            tmp_cfg.write_text(json.dumps(base_cfg, ensure_ascii=False), encoding="utf-8")
            win = StrategyWorkbench(
                config_path=tmp_cfg,
                bridge=bridge,
                auto_refresh_ms=0,
            )
            try:
                win.show()
                app.processEvents()
                # Navigation sections match OnlineTrader-style workbench
                self.assertEqual(win.nav_tabs.count(), 4)
                expected_rows = len(base_cfg["symbols"])
                self.assertEqual(win.cfg_sym_table.rowCount(), expected_rows)
                self.assertEqual(win.session_table.rowCount(), expected_rows)

                # Edit trade parameter via exposed StrategyParametersPanel and save
                win._show_section(2, 1)
                app.processEvents()
                panel = win.strategy_params_panel
                panel.parameter_fields["max_volume"].setText("12")
                panel.parameter_switches["half_close_enabled"].setChecked(True)
                self.assertIn("已修改", panel.dirty_label.text())
                panel.save_button.click()
                self.assertEqual(win.config["trade"]["max_volume"], 12)
                self.assertTrue(win.config["trade"]["half_close_enabled"])
                reloaded = json.loads(tmp_cfg.read_text(encoding="utf-8"))
                self.assertEqual(reloaded["trade"]["max_volume"], 12)
                self.assertTrue(reloaded["trade"]["half_close_enabled"])

                # Invalid input blocks save and highlights field
                panel.parameter_fields["risk_per_trade_ratio"].setText("1.5")
                panel.save_button.click()
                self.assertFalse(panel.feedback_label.isHidden())
                self.assertIn("比例值", panel.feedback_label.text())
                self.assertEqual(win.config["trade"]["risk_per_trade_ratio"], "0.002")

                # Edit symbol offsets and verify persistence
                first_cid = win.config["symbols"][0]["contract_id"]
                orig_spec = dict(win.config["symbols"][0])
                orig_spec["open_offset"] = "45.0"
                self.assertTrue(win.edit_symbol(first_cid, orig_spec))
                reloaded2 = json.loads(tmp_cfg.read_text(encoding="utf-8"))
                self.assertEqual(reloaded2["symbols"][0]["open_offset"], "45.0")

                # Feed a simulated tick event and verify strategy explanation card + table update
                win._show_section(0, 0)
                win.sym_table.selectRow(0)
                win._on_tick_events(
                    [
                        {
                            "contract_id": first_cid,
                            "last": "4010.0",
                            "bid1": "4009.8",
                            "ask1": "4010.2",
                            "day_high": "4020.0",
                            "day_low": "3970.0",
                            "trigger_prices": {"LONG": "4015.0", "SHORT": "3975.0"},
                            "geometry_limit": "88.4",
                            "amplitude": "50.0",
                            "bars": [(29955000, "4000", "4012", "3998", "4010")],
                            "outcome": {"decision": {"reason": "TRIGGER_NOT_REACHED"}},
                            "exec_result": None,
                            "strategy_state": {
                                "position": None,
                                "day_stop": False,
                                "day_stop_reason": None,
                                "net_loss": "0",
                                "stop_streak": 0,
                                "target_count": 0,
                                "daily_orders_count": 1,
                                "pending_order": None,
                            },
                        }
                    ]
                )
                app.processEvents()
                self.assertEqual(win.sym_table.item(0, 1).text(), "4010")
                self.assertIn("4015", win.decision_fields["多头触发"].text())
                self.assertIn("3975", win.decision_fields["空头触发"].text())
                self.assertEqual(win.decision_fields["行情时间"].text(), "未知")
                self.assertIn("价格尚未到达多/空触发线", win.decision_reason.text())
                self.assertFalse(hasattr(win, "candles_widget"))
            finally:
                win.close()
                app.processEvents()

    def test_state_store_loads_utf8_bom(self) -> None:
        import tempfile
        from strategy_core.state import StateStore

        with tempfile.TemporaryDirectory() as tmpdir:
            state_file = Path(tmpdir) / "state_bom.json"
            # Simulate Windows PowerShell Set-Content -Encoding UTF8 (writes UTF-8 BOM)
            state_file.write_bytes(b"\xef\xbb\xbf{}\r\n")
            self.assertEqual(StateStore(state_file).load(), {})

            payload = {"CFFEX.IF2701": {"day_stop": True, "daily_orders_count": 2}}
            state_file.write_text(json.dumps(payload), encoding="utf-8-sig")
            loaded = StateStore(state_file).load()
            self.assertIn("CFFEX.IF2701", loaded)
            self.assertTrue(loaded["CFFEX.IF2701"]["day_stop"])
            self.assertEqual(loaded["CFFEX.IF2701"]["daily_orders_count"], 2)
            self.assertEqual(loaded["CFFEX.IF2701"]["fills"], [])

    def test_engine_worker_init_failure_recovers_ui_state(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6.QtWidgets import QApplication
            from workbench import StrategyWorkbench
        except ImportError:
            self.skipTest("PySide6 is not installed")
            return

        import tempfile

        app = QApplication.instance() or QApplication([])
        bridge = MockBridge(auto_fill=True)
        from contracts import load_app_config

        cfg_path = Path(__file__).resolve().parents[2] / "config" / "runtime.json"

        with tempfile.TemporaryDirectory() as tmpdir:
            bad_state = Path(tmpdir) / "corrupt_state.json"
            bad_state.write_text("{not-valid-json", encoding="utf-8")

            tmp_cfg = Path(tmpdir) / "symbols_sim.json"
            cfg = load_app_config(cfg_path).config
            cfg["bridge"] = "mock"
            cfg["state_file"] = str(bad_state)
            tmp_cfg.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

            win = StrategyWorkbench(config_path=tmp_cfg, bridge=bridge)
            try:
                win.start_engine()
                self.assertIsNotNone(win._worker)
                self.assertTrue(win._worker.wait(5000))
                app.processEvents()
                # UI must recover from init crash rather than staying stuck in fake-running state
                self.assertTrue(win.start_btn.isEnabled())
                self.assertFalse(win.stop_btn.isEnabled())
                self.assertIn("[ERROR] 引擎异常退出:", win.log_view.toPlainText())
            finally:
                win.close()
                app.processEvents()

    def test_real_workbench_engine_end_to_end_lifecycle_and_restart_no_replay(self) -> None:
        """End-to-end verification through real StrategyWorkbench -> EngineWorker -> MultiSymbolRunner -> MockBridge."""
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6.QtWidgets import QApplication
            from workbench import StrategyWorkbench
        except ImportError:
            self.skipTest("PySide6 is not installed")
            return

        from datetime import datetime, timedelta, timezone
        import tempfile
        import time
        from unittest.mock import patch
        from strategy_core.market.market_data import normalize_ctp_depth
        from strategy_core.state import StateStore

        bj = timezone(timedelta(hours=8))

        class _LiveScriptedFeed:
            def __init__(self, batches: list[list]) -> None:
                self._batches = list(batches)
                self.started_contracts: list[str] = []
                self.received = 0

            def start(self, contracts) -> None:
                self.started_contracts = list(contracts)

            def poll_supervision(self) -> None:
                return None

            def drain_snapshots(self) -> list:
                if not self._batches:
                    return []
                batch = self._batches.pop(0)
                self.received += len(batch)
                return batch

            def status(self) -> dict:
                return {"state": "SUBSCRIBED", "mailbox": {"received_count": self.received}}

            def close(self) -> None:
                return None

        def _q(cid: str, hhmmss: str, px: float, hi: float, lo: float, open_px: float, seq: int):
            exch, sym = cid.split(".", 1)
            return normalize_ctp_depth(
                {
                    "InstrumentID": sym,
                    "ExchangeID": exch,
                    "ActionDay": "20261218",
                    "TradingDay": "20261218",
                    "UpdateTime": hhmmss,
                    "UpdateMillisec": 0,
                    "LastPrice": px,
                    "OpenPrice": open_px,
                    "HighestPrice": hi,
                    "LowestPrice": lo,
                    "BidPrice1": px,
                    "AskPrice1": px,
                    "UpperLimitPrice": px + 500.0,
                    "LowerLimitPrice": px - 500.0,
                },
                contract_id=cid,
                source_epoch=1,
                recv_seq=seq,
                received_mono_ns=time.monotonic_ns(),
                tick_size="1",
                source_time_utc=f"2026-12-18T{hhmmss}+08:00",
            )

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "e2e_state.json"
            tmp_cfg = Path(tmpdir) / "symbols_e2e.json"
            cfg = {
                "bridge": "mock",
                "state_file": str(state_path),
                "trade": {
                    "block_trading_breaks": False,
                    "geometry_filter_enabled": False,
                    "first_minute_jump_block_enabled": False,
                    "first_minute_hysteresis_enabled": False,
                    "morning_open_gap_block_enabled": True,
                    "morning_open_gap_ratio": "0.03",
                    "near_limit_block_enabled": False,
                    "take_profit_limit_block_enabled": False,
                    "no_open_after_open": False,
                    "no_open_before_close_minutes": "0",
                    "close_before_seconds": 0,
                    "max_quote_age_seconds": "0",
                    "min_days_to_expiry": 5,
                    "half_close_enabled": True,
                    "protect_80_enabled": True,
                    "protect_80_ratio": "0.8",
                    "protect_keep_ratio": "0.5",
                    "stop_day_on_profit": True,
                },
                "symbols": [
                    {
                        "name": "螺纹",
                        "contract_id": "SHFE.rb2701",
                        "wh6_code": "rb2701",
                        "tick_size": "1",
                        "multiplier": "10",
                        "open_offset": "20",
                        "stop_offset": "10",
                        "profit_offset": "30",
                        "half_close_ratio": "0.5",
                        "order_volume": 2,
                        "expiry_date": "2027-01-15",
                        "enabled": True,
                    },
                    {
                        "name": "临期豆油",
                        "contract_id": "DCE.y2701",
                        "wh6_code": "y2701",
                        "tick_size": "1",
                        "multiplier": "10",
                        "open_offset": "20",
                        "stop_offset": "10",
                        "profit_offset": "30",
                        "half_close_ratio": "0.5",
                        "order_volume": 1,
                        "expiry_date": "2026-12-20",
                        "enabled": True,
                    },
                ],
            }
            tmp_cfg.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

            # Batch 1: rb2701 NORMAL_ENTRY (2 lots) + y2701 EXPIRY_ENTRY_BLOCK (2 days <= 5)
            # Batch 2: rb2701 PARTIAL_STAGE_1 (close 1 lot)
            # Batch 3: rb2701 PROTECTION_ACTIVATED
            # Batch 4: rb2701 TAKE_PROFIT (close remaining 1 lot -> day_stop=True)
            batches = [
                [
                    _q("SHFE.rb2701", "09:10:00", 3520.0, 3520.0, 3500.0, 3505.0, 1),
                    _q("DCE.y2701", "09:10:00", 8020.0, 8020.0, 8000.0, 8005.0, 2),
                ],
                [_q("SHFE.rb2701", "09:11:00", 3535.0, 3535.0, 3500.0, 3505.0, 3)],
                [_q("SHFE.rb2701", "09:12:00", 3544.0, 3544.0, 3500.0, 3505.0, 4)],
                [_q("SHFE.rb2701", "09:13:00", 3551.0, 3551.0, 3500.0, 3505.0, 5)],
            ]
            bridge = MockBridge(auto_fill=True)
            bridge.connect()
            feed = _LiveScriptedFeed(batches)

            class _FixedDayDatetime(datetime):
                @classmethod
                def now(cls, tz=None):
                    base = datetime(2026, 12, 18, 9, 15, 0, tzinfo=bj)
                    return base.astimezone(tz) if tz is not None else base.replace(tzinfo=None)

            with patch("strategy_core.runtime.runner.datetime", _FixedDayDatetime):
                win = StrategyWorkbench(
                    config_path=tmp_cfg,
                    bridge=bridge,
                    market_feed=feed,
                    auto_refresh_ms=0,
                )
                try:
                    self.assertTrue(win.start_engine(interactive=False))
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline:
                        app.processEvents()
                        if len(bridge.submitted_intents) >= 3 and not feed._batches:
                            break
                        time.sleep(0.05)
                    win.stop_engine()
                    assert win._worker is not None
                    self.assertTrue(win._worker.wait(5000))
                    app.processEvents()
                finally:
                    win.close()
                    app.processEvents()

            # Real workbench engine path executed OPEN 2 -> CLOSE_TODAY 1 -> CLOSE_TODAY 1 on rb2701; 0 orders on y2701
            self.assertEqual(
                [(i.contract, i.side, i.offset, i.quantity) for i in bridge.submitted_intents],
                [
                    ("SHFE.rb2701", "BUY", "OPEN", 2),
                    ("SHFE.rb2701", "SELL", "CLOSE_TODAY", 1),
                    ("SHFE.rb2701", "SELL", "CLOSE_TODAY", 1),
                ],
            )
            persisted = StateStore(state_path).load()
            self.assertTrue(persisted["SHFE.rb2701"]["day_stop"])
            self.assertIsNone(persisted["SHFE.rb2701"]["position"])
            self.assertEqual(persisted["DCE.y2701"]["expiry_days_checked"], 2)

            # Restart Workbench on same StateStore with same entry signal -> MUST NOT replay old entry!
            count_before_restart = len(bridge.submitted_intents)
            feed2 = _LiveScriptedFeed([[_q("SHFE.rb2701", "09:20:00", 3520.0, 3520.0, 3500.0, 3505.0, 6)]])
            with patch("strategy_core.runtime.runner.datetime", _FixedDayDatetime):
                win2 = StrategyWorkbench(
                    config_path=tmp_cfg,
                    bridge=bridge,
                    market_feed=feed2,
                    auto_refresh_ms=0,
                )
                try:
                    self.assertTrue(win2.start_engine(interactive=False))
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline:
                        app.processEvents()
                        if not feed2._batches:
                            break
                        time.sleep(0.05)
                    win2.stop_engine()
                    assert win2._worker is not None
                    self.assertTrue(win2._worker.wait(5000))
                    app.processEvents()
                finally:
                    win2.close()
                    app.processEvents()
            self.assertEqual(len(bridge.submitted_intents), count_before_restart)

    def test_rr10_and_rr11_mock_workbench_lifecycle_preserves_wh6_state_and_blocks_unmanaged_switch(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6.QtWidgets import QApplication
            from workbench import StrategyWorkbench
        except ImportError:
            self.skipTest("PySide6 is not installed")
            return

        import tempfile
        from contracts import DEFAULT_MOCK_STATE_FILE, DEFAULT_WH6_STATE_FILE
        from strategy_core.state import StateStore, default_symbol_state

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / "config"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            runtime_path = cfg_dir / "runtime.json"
            runtime_path.write_text(
                json.dumps(
                    {
                        "bridge": "wh6",
                        "state_file": DEFAULT_WH6_STATE_FILE,
                        "trade": {"block_trading_breaks": False},
                        "symbols": [
                            {
                                "name": "螺纹钢",
                                "contract_id": "SHFE.rb2701",
                                "wh6_code": "rb2701",
                                "tick_size": "1",
                                "multiplier": "10",
                                "open_offset": "20",
                                "stop_offset": "10",
                                "profit_offset": "30",
                                "order_volume": 1,
                                "enabled": True,
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            # Seed real WH6 state file
            wh6_state_path = (root / DEFAULT_WH6_STATE_FILE).resolve()
            wh6_seed = default_symbol_state()
            wh6_seed["day_stop"] = True
            wh6_seed["day_stop_reason"] = "WH6_REAL_STATE_MARKER"
            StateStore(wh6_state_path).save({"SHFE.rb2701": wh6_seed})
            wh6_bytes_before = wh6_state_path.read_bytes()

            # Launch Workbench with --bridge mock (using default runtime.json pointing to WH6 path!)
            from strategy_core.market.ctp_market import InMemoryAuxMarketFeedClient

            win = StrategyWorkbench(
                config_path=runtime_path,
                bridge_name="mock",
                market_feed=InMemoryAuxMarketFeedClient(),
                auto_refresh_ms=0,
            )
            try:
                self.assertEqual(win._config_service.state_file_path(), (root / DEFAULT_MOCK_STATE_FILE).resolve())
                self.assertNotIn("SHFE.rb2701", win._saved_states)

                # Out-of-list broker position is now allowed to start (no longer blocks start_engine);
                # unresolved out-of-list pending_order in StateStore still blocks start_engine.
                win._bridge.connect()
                win._bridge.seed_position("CFFEX.IF2701", "LONG", today_qty=1, avg_price="4000")  # type: ignore[attr-defined]
                self.assertTrue(win.start_engine(interactive=False))
                app.processEvents()
                # Mock bridge is CLI-only (W4): no runtime UI bridge dropdown/switcher, prominent env badge shown
                self.assertFalse(hasattr(win, "bridge_combo"))
                self.assertFalse(hasattr(win, "_on_bridge_changed"))
                self.assertIn("MOCK", win.bridge_env_badge.text())
                self.assertIn("MOCK", win.windowTitle())
                self.assertEqual(win._config_service.active_bridge_name, "mock")

                win.stop_engine()
                assert win._worker is not None
                self.assertTrue(win._worker.wait(5000))
                app.processEvents()

                # Unresolved out-of-list pending_order persisted in mock state still blocks start_engine
                mock_state_path = win._config_service.state_file_path()
                st_out = default_symbol_state()
                st_out["pending_order"] = {"order_id": "ORD-OUT-1", "status": "SUBMITTED"}
                StateStore(mock_state_path).save({"CFFEX.IF2701": st_out})
                self.assertFalse(win.start_engine(interactive=False))
                StateStore(mock_state_path).save({})
            finally:
                win.close()
                app.processEvents()

            # WH6 state file MUST be byte-for-byte identical!
            self.assertEqual(wh6_state_path.read_bytes(), wh6_bytes_before)
            self.assertTrue((root / DEFAULT_MOCK_STATE_FILE).exists())

            # Reloading with wh6 bridge restores original WH6 state cleanly
            win_wh6 = StrategyWorkbench(
                config_path=runtime_path,
                bridge_name="wh6",
                auto_refresh_ms=0,
            )
            try:
                self.assertEqual(win_wh6._config_service.state_file_path(), wh6_state_path)
                self.assertEqual(
                    win_wh6._saved_states["SHFE.rb2701"]["day_stop_reason"],
                    "WH6_REAL_STATE_MARKER",
                )
            finally:
                win_wh6.close()
                app.processEvents()

    def test_transient_positions_unavailable_suppressed_and_persistent_consolidated(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6.QtWidgets import QApplication
            from workbench import StrategyWorkbench
        except ImportError:
            self.skipTest("PySide6 is not installed")
            return

        app = QApplication.instance() or QApplication([])
        win = StrategyWorkbench(
            config_path=Path(__file__).resolve().parents[2] / "config" / "runtime.json",
            bridge_name="mock",
            auto_refresh_ms=0,
        )
        try:
            logged: list[str] = []
            win.append_log = logged.append  # type: ignore[method-assign]

            def _ev(cid: str, warns: list[str]) -> dict:
                return {
                    "contract_id": cid,
                    "outcome": {"decision": {"action": "HOLD", "reason": "NO_SIGNAL"}, "warnings": warns},
                    "strategy_state": {},
                }

            cids = ["DCE.y2705", "DCE.p2705", "CZCE.OI705", "SHFE.ru2705"]

            # 1) Single transient batch with POSITIONS_UNAVAILABLE across 4 symbols -> zero log spam
            win._on_tick_events([_ev(c, ["POSITIONS_UNAVAILABLE"]) for c in cids])
            self.assertEqual([m for m in logged if "W123" in m], [])
            self.assertEqual(win._latest_warnings["DCE.y2705"], ["POSITIONS_UNAVAILABLE"])

            # Recovers on next batch -> still zero spam
            win._on_tick_events([_ev(c, []) for c in cids])
            self.assertEqual([m for m in logged if "W123" in m], [])

            # 2) Two consecutive batches with POSITIONS_UNAVAILABLE -> exactly ONE consolidated [WARN]
            win._on_tick_events([_ev(c, ["POSITIONS_UNAVAILABLE"]) for c in cids])
            win._on_tick_events([_ev(c, ["POSITIONS_UNAVAILABLE"]) for c in cids])
            w123_logs = [m for m in logged if "W123" in m]
            self.assertEqual(len(w123_logs), 1)
            self.assertIn("共 4 个合约", w123_logs[0])

            # Third consecutive batch stays deduplicated (still 1 warning)
            win._on_tick_events([_ev(c, ["POSITIONS_UNAVAILABLE"]) for c in cids])
            self.assertEqual(len([m for m in logged if "W123" in m]), 1)

            # Recovery emits one [INFO] restored line
            win._on_tick_events([_ev(c, []) for c in cids])
            self.assertTrue(any("持仓表读取已恢复正常" in m for m in logged))
        finally:
            win.close()
            app.processEvents()


if __name__ == "__main__":
    unittest.main()
