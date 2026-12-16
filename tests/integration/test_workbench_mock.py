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
        cfg_path = Path(__file__).resolve().parents[2] / "config" / "symbols_sim.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))

        mapping = extract_wh6_contract_map(cfg)
        self.assertEqual(mapping["CFFEX.IF2612"], "IF2612")
        self.assertEqual(mapping["DCE.y2701"], "y2701")
        self.assertEqual(mapping["SHFE.ru2701"], "ru2701")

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
        bridge.seed_position("CFFEX.IF2612", "LONG", today_qty=2, avg_price="3980.0")

        cfg_path = Path(__file__).resolve().parents[2] / "config" / "symbols_sim.json"
        win = StrategyWorkbench(
            config_path=cfg_path,
            bridge=bridge,
            auto_refresh_ms=0,
        )
        try:
            launch_res = win.launch_terminal()
            self.assertIsNotNone(launch_res)
            assert launch_res is not None
            self.assertTrue(launch_res.connected)
            self.assertEqual(win.sym_table.rowCount(), 3)
            self.assertEqual(win.pos_table.rowCount(), 1)
            self.assertEqual(win.pos_table.item(0, 0).text(), "CFFEX.IF2612")
            self.assertEqual(win.pos_table.item(0, 2).text(), "2")

            # Add 4 contracts (黄金, 棕榈油, 橡胶, 塑料) and sync watchlist
            for name, cid in [
                ("黄金", "SHFE.au2702"),
                ("棕榈油", "DCE.p2701"),
                ("橡胶", "SHFE.ru2701"),
                ("塑料", "DCE.l2701"),
            ]:
                win.add_symbol(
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
            # SHFE.ru2701 is already in symbols_sim.json, so 3 new added -> total 6
            self.assertEqual(win.sym_table.rowCount(), 6)
            sync_res = win.sync_watchlist_to_bridge()
            self.assertIsNotNone(sync_res)
            assert sync_res is not None
            self.assertTrue(sync_res.ok)
            self.assertEqual(len(bridge.get_watchlist()), 6)
            self.assertIn("SHFE.au2702", bridge.get_watchlist())
            self.assertIn("DCE.p2701", bridge.get_watchlist())
            self.assertIn("DCE.l2701", bridge.get_watchlist())
        finally:
            win.close()
            app.processEvents()


if __name__ == "__main__":
    unittest.main()
