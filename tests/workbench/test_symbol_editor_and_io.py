"""Tests for ported OnlineTrader symbol identity, CSV/XLSX IO, SymbolEditorDialog, and batch CRUD."""

from __future__ import annotations

from datetime import date
import json
import os
from pathlib import Path
import sys
import tempfile
import time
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
    match_product_candidates,
    product_display_name,
    resolve_contract,
    resolve_product,
    suggest_contracts,
    validate_configured_contract,
)
from workbench.services.config_service import WorkbenchConfigService
from workbench.services.main_contract_service import (
    MainContractLookupError,
    MainContractResolver,
    parse_sina_main_contract,
)
from workbench.services.symbol_io import (
    SymbolIoError,
    export_symbols_csv_bytes,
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
        self.assertEqual(resolve_product("ag"), ("SHFE", "ag"))
        self.assertEqual(resolve_product("y"), ("DCE", "y"))
        self.assertEqual(resolve_product("棕榈"), ("DCE", "p"))
        self.assertEqual(resolve_product("SHFE.ag"), ("SHFE", "ag"))
        self.assertIsNone(resolve_product("DCE.ag"))
        self.assertEqual(match_product_candidates("y"), [("DCE", "y")])


class TestMainContractService(unittest.TestCase):
    def test_parse_commodity_prefers_main_flag_and_normalizes_czce(self) -> None:
        ref = date(2026, 12, 21)
        ag_payload = "\n".join(
            [
                'var hq_str_nf_AG0="白银连续,150000,10175,10463,10085,10263,10259,10263,10263,10239,10351,3,5,278353,803209,沪,白银,2026-12-21,1,0";',
                'var hq_str_nf_AG2701="白银2701,150000,10180,10458,10083,10254,10230,10259,10254,10252,10347,1,1,17691,22411,沪,白银,2026-12-21,0,0";',
                'var hq_str_nf_AG2702="白银2702,150000,10175,10463,10085,10263,10259,10263,10263,10239,10351,3,5,278353,803209,沪,白银,2026-12-21,1,0";',
                'var hq_str_nf_AG2704="白银2704,150000,10150,10479,10102,10277,10276,10281,10277,10258,10365,7,10,999999,999999,沪,白银,2026-12-21,0,0";',
            ]
        )
        self.assertEqual(parse_sina_main_contract(ag_payload, "SHFE", "ag", today=ref), "SHFE.ag2702")

        oi_payload = "\n".join(
            [
                'var hq_str_nf_OI0="菜油连续,150000,9195,9385,9195,9300,9299,9300,9300,9299,9262,8,177,213136,201934,郑,菜油,2026-12-21,1,0";',
                'var hq_str_nf_OI2701="菜油2701,150000,9559,9739,9558,9634,9634,9635,9634,9646,9636,1,2,34176,19935,郑,菜油,2026-12-21,0,0";',
                'var hq_str_nf_OI2705="菜油2705,150000,9195,9385,9195,9300,9299,9300,9300,9299,9262,8,177,213136,201934,郑,菜油,2026-12-21,1,0";',
            ]
        )
        self.assertEqual(parse_sina_main_contract(oi_payload, "CZCE", "OI", today=ref), "CZCE.OI705")

    def test_parse_cffex_matches_continuous_quote_and_skips_expired(self) -> None:
        ref = date(2026, 12, 21)

        def _row(o: str, h: str, l: str, c: str, vol: str, oi: str, d: str) -> str:
            fields = [o, h, l, c, vol, "0", oi] + ["0"] * 29 + [d]
            return ",".join(fields)

        payload = "\n".join(
            [
                f'var hq_str_nf_IC0="{_row("6330", "6504", "6325", "6445", "90896", "152731", "2026-12-21")}";',
                f'var hq_str_nf_IC2611="{_row("6330", "6504", "6325", "6445", "90896", "152731", "2026-12-21")}";',
                f'var hq_str_nf_IC2701="{_row("6436", "6594", "6436", "6539", "42126", "65530", "2026-12-21")}";',
                f'var hq_str_nf_IC2703="{_row("6330", "6504", "6325", "6445", "90896", "152731", "2026-12-21")}";',
            ]
        )
        self.assertEqual(parse_sina_main_contract(payload, "CFFEX", "IC", today=ref), "CFFEX.IC2703")

    def test_resolver_caches_and_raises_on_failure(self) -> None:
        ref = date(2026, 12, 21)
        calls: list[str] = []
        now = [100.0]
        payload = (
            'var hq_str_nf_AG2702="白银2702,150000,10175,10463,10085,10263,10259,10263,10263,'
            '10239,10351,3,5,278353,803209,沪,白银,2026-12-21,1,0";'
        )

        def _fake_fetch(url: str, timeout: float) -> str:
            del timeout
            calls.append(url)
            if "nf_Y" in url:
                raise TimeoutError("offline")
            return payload

        resolver = MainContractResolver(fetcher=_fake_fetch, cache_ttl_seconds=60.0, clock=lambda: now[0])
        self.assertEqual(resolver.resolve("ag", today=ref), "SHFE.ag2702")
        self.assertEqual(resolver.resolve("SHFE.ag", today=ref), "SHFE.ag2702")
        self.assertEqual(len(calls), 1)
        now[0] += 61.0
        self.assertEqual(resolver.resolve("ag", today=ref), "SHFE.ag2702")
        self.assertEqual(len(calls), 2)
        with self.assertRaises(MainContractLookupError):
            resolver.resolve("y", today=ref)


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
            csv_path = Path(tmp) / "symbols.csv"
            save_symbols_file(sample, csv_path)
            parsed_file = load_symbols_file(csv_path, [], mode="replace", today=ref)
            self.assertEqual(len(parsed_file), 2)
            self.assertEqual(parsed_file[0]["tick_size"], "2")
            self.assertEqual(parsed_file[1]["multiplier"], "200")

            # Legacy .xlsx path is explicitly rejected with clear CSV guidance (W3)
            xlsx_path = Path(tmp) / "symbols.xlsx"
            with self.assertRaises(SymbolIoError) as save_ctx:
                save_symbols_file(sample, xlsx_path)
            self.assertIn("CSV", save_ctx.exception.message)
            self.assertFalse(xlsx_path.exists())

            xlsx_path.write_bytes(b"PK\x03\x04dummy")
            with self.assertRaises(SymbolIoError) as load_ctx:
                load_symbols_file(xlsx_path, [], mode="replace", today=ref)
            self.assertIn("CSV", load_ctx.exception.message)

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
        app = _ensure_qapp()
        main_map = {
            "SHFE.ag": "SHFE.ag2702",
            "DCE.p": "DCE.p2705",
            "DCE.y": "DCE.y2705",
        }
        dlg = SymbolEditorDialog(
            existing_contracts=["DCE.y2705"],
            contract_catalog=["SHFE.ag2701", "SHFE.ag2702", "SHFE.ag2704", "DCE.y2705", "DCE.p2705", "CZCE.OI705"],
            main_contract_resolver=lambda key: main_map[key],
        )

        # Typing 'ag' only shows the single main contract option, not other delivery months.
        dlg._refresh_contract_suggestions("ag")
        dlg._lookup_timer.stop()
        dlg._start_main_contract_lookup()
        deadline = time.monotonic() + 2.0
        while dlg.suggestion_list.count() == 0 and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.01)
        self.assertEqual(dlg.suggestion_list.count(), 1)
        self.assertIn("SHFE.ag2702", dlg.suggestion_list.item(0).text())
        self.assertIn("主连", dlg.suggestion_list.item(0).text())

        # Type Chinese alias to trigger single main contract suggestion
        dlg._refresh_contract_suggestions("棕榈")
        dlg._lookup_timer.stop()
        dlg._start_main_contract_lookup()
        deadline = time.monotonic() + 2.0
        while dlg.suggestion_list.count() == 0 and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.01)
        self.assertEqual(dlg.suggestion_list.count(), 1)
        dlg._on_suggestion_selected(dlg.suggestion_list.item(0))
        self.assertEqual(dlg.fields["code"].text(), "DCE.p2705")
        self.assertEqual(dlg.fields["name"].text(), "棕榈油(大商所)")
        self.assertEqual(dlg.fields["wh6_code"].text(), "p2705")
        self.assertEqual(dlg.fields["tick_size"].text(), "2")
        self.assertEqual(dlg.fields["multiplier"].text(), "10")

        # Partial month input hides suggestions and prompts completing digits.
        dlg._refresh_contract_suggestions("ag27")
        self.assertEqual(dlg.suggestion_list.count(), 0)
        self.assertIn("继续输入完整月份", dlg.contract_hint.text())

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

    def test_dialog_main_contract_lookup_failure_falls_back_cleanly(self) -> None:
        app = _ensure_qapp()

        def _boom(product_key: str) -> str:
            raise RuntimeError(f"network error for {product_key}")

        dlg = SymbolEditorDialog(main_contract_resolver=_boom)
        dlg._refresh_contract_suggestions("ag")
        dlg._lookup_timer.stop()
        dlg._start_main_contract_lookup()
        deadline = time.monotonic() + 2.0
        while "未能获取" not in dlg.contract_hint.text() and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.01)
        self.assertEqual(dlg.suggestion_list.count(), 0)
        self.assertIn("未能获取", dlg.contract_hint.text())
        self.assertIn("完整合约代码", dlg.contract_hint.text())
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
