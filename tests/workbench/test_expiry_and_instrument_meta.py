"""Phase 3 tests: shared instrument metadata, holiday-aware expiry dates, IO/dialog/rollover, and DSV expiry block."""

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

from contracts import (
    AccountSnapshot,
    estimate_contract_expiry_date,
    validate_iso_expiry_date,
    validate_symbol_metadata,
)
from strategy_core.dsv.transition import ordinary_entry
from strategy_core.runtime import (
    build_market_context,
    default_symbol_spec,
    default_trade_settings,
)
from strategy_core.runtime.config_diagnostics import diagnose_config_combinations
from strategy_core.runtime.context_helpers import _resolve_days_to_expiry
from strategy_core.state import default_symbol_state
from workbench.services.config_service import WorkbenchConfigService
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


class TestExpiryAndInstrumentMetadata(unittest.TestCase):
    def test_exchange_expiry_rules_with_verified_holidays(self) -> None:
        ref = date(2026, 12, 22)
        cases = [
            ("SHFE.ru2705", "2027-05-17"),  # May 15 Sat -> Mon May 17
            ("SHFE.ag2702", "2027-02-15"),  # Mon Feb 15 after Spring Festival
            ("SHFE.cu2701", "2027-01-15"),
            ("DCE.y2705", "2027-05-19"),  # 10th trading day after May 1-5 holiday
            ("DCE.jd2702", "2027-02-23"),  # 4th-to-last trading day of Feb 2027
            ("CZCE.OI705", "2027-05-19"),
            ("CZCE.SR705", "2027-05-19"),
            ("CFFEX.IC2703", "2027-03-19"),  # 3rd Friday of Mar 2027
            ("INE.sc2701", "2026-12-31"),  # last trading day of month before Jan 2027
            ("INE.sc2702", "2027-01-29"),  # last trading day of month before Feb 2027
        ]
        for cid, expected in cases:
            with self.subTest(contract_id=cid):
                exp, source = estimate_contract_expiry_date(cid, today=ref)
                self.assertEqual(exp, expected)
                self.assertEqual(source, "EXCHANGE_RULE_WITH_HOLIDAYS")

        exp_far, source_far = estimate_contract_expiry_date("DCE.y2905", today=ref)
        self.assertIsNotNone(exp_far)
        self.assertEqual(source_far, "EXCHANGE_RULE_WEEKDAYS_ONLY")

        exp_bad, source_bad = estimate_contract_expiry_date("BAD_CONTRACT", today=ref)
        self.assertIsNone(exp_bad)
        self.assertEqual(source_bad, "UNKNOWN")

    def test_default_symbol_configs_have_valid_expiry_and_no_meta_mismatch(self) -> None:
        ref = date(2026, 12, 22)
        trade = json.loads((ROOT / "config" / "trade.json").read_text(encoding="utf-8"))
        for fname in ("symbols.json", "symbols_night.json"):
            with self.subTest(file=fname):
                data = json.loads((ROOT / "config" / fname).read_text(encoding="utf-8"))
                symbols = data["symbols"]
                self.assertGreater(len(symbols), 0)
                for sym in symbols:
                    cid = sym["contract_id"]
                    exp = validate_iso_expiry_date(sym.get("expiry_date"))
                    self.assertIsNotNone(exp, f"{fname}:{cid} missing/invalid expiry_date")
                    expected, _ = estimate_contract_expiry_date(cid, today=ref)
                    self.assertEqual(exp, expected, f"{fname}:{cid} expiry_date mismatch")
                diags = diagnose_config_combinations(trade, symbols)
                codes = {d["code"] for d in diags}
                self.assertNotIn("EXPIRY_DATA_MISSING", codes)
                self.assertNotIn("INSTRUMENT_META_MISMATCH", codes)

    def test_instrument_meta_mismatch_warns_without_mutating_config(self) -> None:
        bad_sym = {
            "name": "豆油(大商所)",
            "contract_id": "DCE.y2705",
            "wh6_code": "y2705",
            "expiry_date": "2027-05-19",
            "tick_size": "5",  # standard is 2
            "multiplier": "20",  # standard is 10
            "enabled": True,
        }
        snapshot_before = dict(bad_sym)
        mismatches = validate_symbol_metadata(bad_sym)
        self.assertEqual({m["field"] for m in mismatches}, {"tick_size", "multiplier"})
        self.assertEqual(bad_sym, snapshot_before)

        diags = diagnose_config_combinations({"min_days_to_expiry": 5}, [bad_sym])
        mismatch_diag = next((d for d in diags if d["code"] == "INSTRUMENT_META_MISMATCH"), None)
        self.assertIsNotNone(mismatch_diag)
        assert mismatch_diag is not None
        self.assertEqual(mismatch_diag["level"], "warning")
        self.assertEqual(mismatch_diag["contracts"], ["DCE.y2705"])
        self.assertEqual(bad_sym, snapshot_before)

    def test_symbol_io_csv_and_xlsx_roundtrip_and_invalid_expiry_rejected(self) -> None:
        ref = date(2026, 12, 22)
        sample = [
            {
                "name": "豆油(大商所)",
                "contract_id": "DCE.y2705",
                "wh6_code": "y2705",
                "expiry_date": "2027-05-19",
                "enabled": True,
                "tick_size": "2",
                "multiplier": "10",
                "open_offset": "54",
                "stop_offset": "11",
                "profit_offset": "49",
                "half_close_ratio": "0.4",
                "hysteresis_points": "0",
                "order_volume": 1,
            }
        ]
        csv_bytes = export_symbols_csv_bytes(sample)
        parsed_csv = parse_symbols_csv_text(csv_bytes, [], mode="replace", today=ref)
        self.assertEqual(parsed_csv[0]["expiry_date"], "2027-05-19")

        with tempfile.TemporaryDirectory() as tmp:
            xlsx_path = Path(tmp) / "symbols.xlsx"
            save_symbols_file(sample, xlsx_path)
            parsed_xlsx = load_symbols_file(xlsx_path, [], mode="replace", today=ref)
            self.assertEqual(parsed_xlsx[0]["expiry_date"], "2027-05-19")

        # Legacy CSV without expiry_date auto-fills standard expiry date
        legacy_csv = "品种名,合约代码,开仓偏移,止损偏移,止盈偏移\r\n白银,ag2702,182,50,164\r\n"
        parsed_legacy = parse_symbols_csv_text(legacy_csv, [], mode="replace", today=ref)
        self.assertEqual(parsed_legacy[0]["expiry_date"], "2027-02-15")

        # Invalid expiry date raises SymbolIoError on field="expiry_date"
        bad_csv = "合约代码,开仓偏移,止损偏移,止盈偏移,到期日\r\nDCE.y2705,54,11,49,2027/05/19\r\n"
        with self.assertRaises(SymbolIoError) as ctx:
            parse_symbols_csv_text(bad_csv, [], mode="replace", today=ref)
        self.assertEqual(ctx.exception.field, "expiry_date")

    def test_dialog_autofills_validates_and_saves_expiry_date(self) -> None:
        _ensure_qapp()
        dlg = SymbolEditorDialog()
        dlg.fields["code"].setText("SHFE.ru2705")
        self.assertEqual(dlg.fields["expiry_date"].text(), "2027-05-17")

        # Switching contract while expiry matches auto value refreshes it
        dlg.fields["code"].setText("DCE.y2705")
        self.assertEqual(dlg.fields["expiry_date"].text(), "2027-05-19")

        # Rejects malformed date
        dlg.fields["expiry_date"].setText("2027-02-30")
        self.assertFalse(dlg.validate_and_accept())
        self.assertTrue(bool(dlg.fields["expiry_date"].property("invalid")))

        # Accepts valid custom date
        dlg.fields["expiry_date"].setText("2027-05-18")
        self.assertTrue(dlg.validate_and_accept())
        assert dlg.result_spec is not None
        self.assertEqual(dlg.result_spec["expiry_date"], "2027-05-18")
        dlg.close()

    def test_config_service_add_edit_and_rollover_refresh_expiry_date(self) -> None:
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
            (cfg_dir / "symbols.json").write_text(json.dumps({"symbols": []}), encoding="utf-8")
            svc = WorkbenchConfigService(cfg_dir / "runtime.json")

            added = svc.add_symbol(
                {
                    "name": "豆油(大商所)",
                    "contract_id": "DCE.y2705",
                    "open_offset": "54",
                    "stop_offset": "11",
                    "profit_offset": "49",
                },
                engine_running=False,
            )
            self.assertTrue(added.ok)
            sym = svc.find_symbol("DCE.y2705")
            self.assertIsNotNone(sym)
            assert sym is not None
            self.assertEqual(sym["expiry_date"], "2027-05-19")

            rolled = svc.rollover_symbol("DCE.y2705", "DCE.y2709", engine_running=False, latest_snapshot=None)
            self.assertTrue(rolled.ok)
            rolled_sym = svc.find_symbol("DCE.y2709")
            self.assertIsNotNone(rolled_sym)
            assert rolled_sym is not None
            expected_y2709, _ = estimate_contract_expiry_date("DCE.y2709", today=date(2026, 12, 22))
            self.assertEqual(rolled_sym["expiry_date"], expected_y2709)
            self.assertNotEqual(rolled_sym["expiry_date"], "2027-05-19")

            edited_spec = dict(rolled_sym)
            edited_spec["contract_id"] = "SHFE.ru2705"
            edited = svc.edit_symbol("DCE.y2709", edited_spec, engine_running=False)
            self.assertTrue(edited.ok)
            ru_sym = svc.find_symbol("SHFE.ru2705")
            self.assertIsNotNone(ru_sym)
            assert ru_sym is not None
            self.assertEqual(ru_sym["expiry_date"], "2027-05-17")

    def test_ordinary_entry_blocks_near_configured_expiry_date(self) -> None:
        from decimal import Decimal

        spec = default_symbol_spec() | {
            "contract_id": "DCE.y2705",
            "expiry_date": "2027-05-19",
            "tick_size": "2",
            "multiplier": "10",
            "open_offset": "54",
            "stop_offset": "11",
            "profit_offset": "49",
            "order_volume": 1,
        }
        trade = default_trade_settings() | {"min_days_to_expiry": 5, "no_open_after_open": False}
        state = default_symbol_state()
        state["trading_day"] = "2027-05-15"
        frame = {"wall_time": "2027-05-15T10:00:05+08:00"}
        days_to_expiry = _resolve_days_to_expiry(frame, spec, "2027-05-15")
        self.assertEqual(days_to_expiry, 4)

        snap = AccountSnapshot(
            captured_at="2027-05-15T10:00:05+08:00",
            available=Decimal("500000"),
            equity=Decimal("500000"),
            risk_ratio=Decimal("0.10"),
        )
        market = build_market_context(
            snap,
            tick={
                "instrument": "DCE.y2705",
                "last": "8100",
                "bid1": "8098",
                "ask1": "8100",
                "day_high": "8100",
                "day_low": "7990",
                "upper_limit": "8600",
                "lower_limit": "7400",
                "tick_size": "2",
                "native_time": "2027-05-15T10:00:05+08:00",
                "quality": "VALID",
            },
            session_open="2027-05-15T09:00:00+08:00",
            session_close="2027-05-15T15:00:00+08:00",
            multiplier="10",
            days_to_expiry=days_to_expiry,
        )
        decision = ordinary_entry(
            state,
            frame,
            market,
            spec,
            trade,
            active_symbols=set(),
            open_symbols=set(),
        )
        self.assertEqual(decision["reason"], "EXPIRY_ENTRY_BLOCK")
        self.assertEqual(decision["days_to_expiry"], 4)


if __name__ == "__main__":
    unittest.main()
