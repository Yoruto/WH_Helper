"""Tests for ported OnlineTrader symbol identity, CSV/XLSX IO, SymbolEditorDialog, and batch CRUD."""

from __future__ import annotations

from datetime import date
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from PySide6.QtWidgets import QApplication

from contracts import AccountSnapshot, Position
from workbench.instrument_identity import (
    ContractIdentityError,
    default_tick_and_multiplier,
    product_display_name,
    resolve_contract,
    suggest_contracts,
    validate_configured_contract,
)
from workbench.services.config_service import WorkbenchConfigService
from workbench.services.symbol_io import (
    SymbolIoError,
    export_symbols_csv_bytes,
    export_symbols_xlsx_bytes,
    load_symbols_file,
    parse_symbols_csv_text,
    save_symbols_file,
)
from workbench.views.symbol_dialog import SymbolEditorDialog


def _ensure_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


class TestInstrumentIdentity(unittest.TestCase):
    def test_resolve_short_chinese_and_czce_four_digit(self) -> None:
        ref = date(2026, 12, 18)
        self.assertEqual(resolve_contract("y2705", today=ref), "DCE.y2705")
        self.assertEqual(resolve_contract("豆油2705", today=ref), "DCE.y2705")
        self.assertEqual(resolve_contract("棕榈油2705", today=ref), "DCE.p2705")
        self.assertEqual(resolve_contract("OI2705", today=ref), "CZCE.OI705")
        self.assertEqual(resolve_contract("菜油705", today=ref), "CZCE.OI705")
        self.assertEqual(resolve_contract("橡胶2705", today=ref), "SHFE.ru2705")
        self.assertEqual(resolve_contract("股指5002703", today=ref), "CFFEX.IC2703")
        self.assertEqual(resolve_contract("股指10002703", today=ref), "CFFEX.IM2703")

    def test_reject_expired_contract(self) -> None:
        ref = date(2026, 12, 18)
        with self.assertRaises(ContractIdentityError) as ctx:
            validate_configured_contract("DCE.y2605", today=ref)
        self.assertEqual(ctx.exception.code, "E_SYMBOL_EXPIRED")

    def test_display_name_specs_and_suggestions(self) -> None:
        self.assertEqual(product_display_name("DCE.y2705"), "豆油(大商所)")
        self.assertEqual(default_tick_and_multiplier("DCE.y2705"), ("2", "10"))
        self.assertEqual(default_tick_and_multiplier("CFFEX.IC2703"), ("0.2", "200"))
        matches, ok = suggest_contracts("豆油", today=date(2026, 12, 18))
        self.assertTrue(ok)
        self.assertTrue(any(m.startswith("DCE.y") for m in matches))


class TestSymbolCsvAndXlsxIo(unittest.TestCase):
    def test_csv_and_xlsx_roundtrip_and_onlinetrader_compat(self) -> None:
        ref = date(2026, 12, 18)
        sample = [
            {
                "name": "豆油(大商所)",
                "contract_id": "DCE.y2705",
                "wh6_code": "y2705",
                "enabled": True,
                "tick_size": "2",
                "multiplier": "10",
                "open_offset": "56",
                "stop_offset": "11",
                "profit_offset": "50",
                "half_close_ratio": "0.4",
                "hysteresis_points": "0",
                "order_volume": 1,
                "code_new": "DCE.y2709",
            },
            {
                "name": "1000股指(中金所)",
                "contract_id": "CFFEX.IM2703",
                "wh6_code": "IM2703",
                "enabled": True,
                "tick_size": "0.2",
                "multiplier": "200",
                "open_offset": "70",
                "stop_offset": "15",
                "profit_offset": "63",
                "half_close_ratio": "0.4",
                "hysteresis_points": "0",
                "order_volume": 0,
            },
        ]
        csv_bytes = export_symbols_csv_bytes(sample)
        parsed_csv = parse_symbols_csv_text(csv_bytes, [], mode="replace", today=ref)
        self.assertEqual(len(parsed_csv), 2)
        self.assertEqual(parsed_csv[0]["contract_id"], "DCE.y2705")
        self.assertEqual(parsed_csv[0]["code_new"], "DCE.y2709")
        self.assertEqual(parsed_csv[1]["order_volume"], 0)

        with tempfile.TemporaryDirectory() as tmp:
            xlsx_path = Path(tmp) / "symbols.xlsx"
            save_symbols_file(sample, xlsx_path)
            parsed_xlsx = load_symbols_file(xlsx_path, [], mode="replace", today=ref)
            self.assertEqual(len(parsed_xlsx), 2)
            self.assertEqual(parsed_xlsx[0]["tick_size"], "2")
            self.assertEqual(parsed_xlsx[1]["multiplier"], "200")

        # OnlineTrader minimal CSV format (no tick_size/multiplier/wh6_code)
        ot_csv = "品种名,合约代码,开仓偏移,止损偏移,止盈偏移,下单手数,半仓比例\r\n菜油,OI2705,70,15,63,自动,40%\r\n"
        merged = parse_symbols_csv_text(ot_csv, sample, mode="merge", today=ref)
        self.assertEqual(len(merged), 3)
        oi = next(r for r in merged if r["contract_id"] == "CZCE.OI705")
        self.assertEqual(oi["wh6_code"], "OI705")
        self.assertEqual(oi["tick_size"], "1")
        self.assertEqual(oi["multiplier"], "10")
        self.assertEqual(oi["half_close_ratio"], "0.4")
        self.assertEqual(oi["order_volume"], 0)

        with self.assertRaises(SymbolIoError):
            parse_symbols_csv_text(
                "合约代码,开仓偏移,止损偏移,止盈偏移\r\nBADCODE,10,5,20\r\n", [], mode="replace", today=ref
            )


class TestSymbolEditorDialogAndBatchService(unittest.TestCase):
    def test_dialog_autocomplete_and_validation(self) -> None:
        _ensure_qapp()
        dlg = SymbolEditorDialog(
            existing_contracts=["DCE.y2705"],
            contract_catalog=["DCE.y2705", "DCE.p2705", "CZCE.OI705", "CFFEX.IC2703"],
        )
        # Type Chinese alias to trigger suggestions
        dlg._refresh_contract_suggestions("棕榈")
        self.assertEqual(dlg.suggestion_list.count(), 1)
        dlg._on_suggestion_selected(dlg.suggestion_list.item(0))
        self.assertEqual(dlg.fields["code"].text(), "DCE.p2705")
        self.assertEqual(dlg.fields["name"].text(), "棕榈油(大商所)")
        self.assertEqual(dlg.fields["wh6_code"].text(), "p2705")
        self.assertEqual(dlg.fields["tick_size"].text(), "2")
        self.assertEqual(dlg.fields["multiplier"].text(), "10")

        # Set offsets, auto volume, 45% half close, and rollover target
        dlg.fields["open_offset"].setText("74")
        dlg.fields["stop_offset"].setText("16")
        dlg.fields["profit_offset"].setText("67")
        dlg.volume_mode.setCurrentIndex(0)  # 自动计算手数
        dlg.fields["half_close_ratio"].setText("45")
        dlg.fields["code_new"].setText("p2709")

        self.assertTrue(dlg.validate_and_accept())
        self.assertIsNotNone(dlg.result_spec)
        assert dlg.result_spec is not None
        self.assertEqual(dlg.result_spec["contract_id"], "DCE.p2705")
        self.assertEqual(dlg.result_spec["order_volume"], 0)
        self.assertEqual(dlg.result_spec["half_close_ratio"], "0.45")
        self.assertEqual(dlg.result_spec["code_new"], "DCE.p2709")
        dlg.close()

    def test_dialog_rejects_duplicate_contract(self) -> None:
        _ensure_qapp()
        dlg = SymbolEditorDialog(existing_contracts=["DCE.y2705"])
        dlg.fields["code"].setText("y2705")
        self.assertFalse(dlg.validate_and_accept())
        self.assertTrue(bool(dlg.fields["code"].property("invalid")))
        self.assertIn("已在监控列表中", dlg.error_label.text())
        dlg.close()

    def test_config_service_import_clear_and_rollover_safety(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "config"
            cfg_dir.mkdir(parents=True)
            (cfg_dir / "runtime.json").write_text(
                json.dumps(
                    {"bridge": "mock", "trade_file": "config/trade.json", "symbols_file": "config/symbols.json"}
                ),
                encoding="utf-8",
            )
            (cfg_dir / "trade.json").write_text(json.dumps({"max_volume": 30}), encoding="utf-8")
            (cfg_dir / "symbols.json").write_text(
                json.dumps(
                    {
                        "symbols": [
                            {
                                "name": "豆油(大商所)",
                                "contract_id": "DCE.y2705",
                                "wh6_code": "y2705",
                                "tick_size": "2",
                                "multiplier": "10",
                                "open_offset": "56",
                                "stop_offset": "11",
                                "profit_offset": "50",
                                "half_close_ratio": "0.4",
                                "order_volume": 1,
                                "code_new": "DCE.y2709",
                            },
                            {
                                "name": "棕榈油(大商所)",
                                "contract_id": "DCE.p2705",
                                "wh6_code": "p2705",
                                "tick_size": "2",
                                "multiplier": "10",
                                "open_offset": "74",
                                "stop_offset": "16",
                                "profit_offset": "67",
                                "half_close_ratio": "0.4",
                                "order_volume": 1,
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )
            svc = WorkbenchConfigService(cfg_dir / "runtime.json")
            held_snap = AccountSnapshot(
                captured_at="2026-12-18T22:30:00+08:00",
                positions=[Position(contract="DCE.y2705", direction="LONG", total_qty=1, today_qty=1, yesterday_qty=0)],
            )

            # Rollover blocked when holding position
            blocked = svc.rollover_symbol("DCE.y2705", "DCE.y2709", engine_running=False, latest_snapshot=held_snap)
            self.assertFalse(blocked.ok)

            # Rollover succeeds when flat
            rolled = svc.rollover_symbol("DCE.y2705", "DCE.y2709", engine_running=False, latest_snapshot=None)
            self.assertTrue(rolled.ok)
            self.assertIsNotNone(svc.find_symbol("DCE.y2709"))
            self.assertIsNone(svc.find_symbol("DCE.y2705"))

            # Clear preserves held contract as soft-disabled
            held_snap2 = AccountSnapshot(
                captured_at="2026-12-18T22:30:00+08:00",
                positions=[Position(contract="DCE.y2709", direction="LONG", total_qty=1, today_qty=1, yesterday_qty=0)],
            )
            cleared = svc.clear_symbols(engine_running=False, latest_snapshot=held_snap2)
            self.assertTrue(cleared.ok)
            self.assertEqual(len(svc.symbols), 1)
            self.assertEqual(svc.symbols[0]["contract_id"], "DCE.y2709")
            self.assertFalse(svc.symbols[0]["enabled"])


if __name__ == "__main__":
    unittest.main()
