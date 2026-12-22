"""Zero-Qt unit tests for Workbench services (ConfigService, params_schema, AccountService)."""

from __future__ import annotations

import ast
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from bridges.mock import MockBridge
from contracts import AccountConnectionReport, AccountConnectionState, BridgeError, BridgeStatus
from workbench.services import (
    AccountService,
    ParamValidationError,
    StartGateAction,
    WorkbenchConfigService,
    compute_dependent_enabled_map,
    detect_account_state_transition,
    diff_trade_settings,
    evaluate_account_connection,
    evaluate_start_gate,
    validate_trade_settings,
)


class ServicesZeroQtTests(unittest.TestCase):
    def test_pure_services_have_no_pyside6_imports(self) -> None:
        svc_root = Path(__file__).resolve().parents[2] / "src" / "workbench" / "services"
        for name in ("models.py", "config_service.py", "params_schema.py", "account_service.py"):
            tree = ast.parse((svc_root / name).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(alias.name.startswith("PySide6"), f"{name} imports {alias.name}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    self.assertFalse(node.module.startswith("PySide6"), f"{name} imports {node.module}")

    def test_params_schema_validation_diff_and_dependents(self) -> None:
        cleaned = validate_trade_settings(
            raw_fields={"max_volume": "10", "risk_ratio": "0.020", "slip": "1.5"},
            raw_switches={"half_close_enabled": True},
            field_types={"max_volume": "int", "risk_ratio": "ratio", "slip": "decimal"},
            field_labels={"max_volume": "最大手数", "risk_ratio": "风险比例", "slip": "滑点"},
            baseline={"max_volume": 5, "risk_ratio": "0.01", "slip": "1", "half_close_enabled": False},
        )
        self.assertEqual(cleaned["max_volume"], 10)
        self.assertEqual(cleaned["risk_ratio"], "0.02")
        self.assertTrue(cleaned["half_close_enabled"])

        with self.assertRaises(ParamValidationError) as ctx:
            validate_trade_settings(
                raw_fields={"risk_ratio": "1.5"},
                raw_switches={},
                field_types={"risk_ratio": "ratio"},
                field_labels={"risk_ratio": "风险比例"},
                baseline={},
            )
        self.assertEqual(ctx.exception.key, "risk_ratio")
        self.assertIn("比例值", str(ctx.exception))

        changed = diff_trade_settings(
            raw_fields={"max_volume": "10"},
            raw_switches={"half_close_enabled": True},
            baseline={"max_volume": 5, "half_close_enabled": True},
        )
        self.assertEqual(changed, ["max_volume"])

        deps = compute_dependent_enabled_map(
            {
                "half_close_enabled": True,
                "half_stage2": False,
                "first_minute_jump_block_enabled": False,
                "first_minute_hysteresis_enabled": True,
            }
        )
        self.assertFalse(deps["half_stage2_trigger_ratio"])
        self.assertTrue(deps["first_minute_observation_seconds"])

    def test_config_service_crud_atomic_trade_save_and_soft_disable(self) -> None:
        from contracts import load_app_config

        base_cfg = load_app_config(Path(__file__).resolve().parents[2] / "config" / "runtime.json").config
        with tempfile.TemporaryDirectory() as tmp:
            tmp_cfg = Path(tmp) / "symbols_sim.json"
            tmp_cfg.write_text(json.dumps(base_cfg, ensure_ascii=False), encoding="utf-8")

            svc = WorkbenchConfigService(tmp_cfg)
            old_trade = svc.config["trade"]
            snap = svc.save_trade_settings({"max_volume": 9})
            self.assertIsNot(svc.config["trade"], old_trade)
            self.assertEqual(snap["max_volume"], 9)

            # Locked when engine is running
            res_locked = svc.add_symbol(
                {
                    "name": "塑料",
                    "contract_id": "DCE.l2701",
                    "open_offset": "20",
                    "stop_offset": "10",
                    "profit_offset": "30",
                },
                engine_running=True,
            )
            self.assertFalse(res_locked.ok)

            # Duplicate contract already in default symbols is rejected explicitly
            existing_cid = svc.symbols[0]["contract_id"]
            res_dup = svc.add_symbol(
                {
                    "name": "重复",
                    "contract_id": existing_cid,
                    "open_offset": "20",
                    "stop_offset": "10",
                    "profit_offset": "30",
                },
                engine_running=False,
            )
            self.assertFalse(res_dup.ok)

            # Add succeeds when idle and fills defaults
            res_add = svc.add_symbol(
                {
                    "name": "塑料",
                    "contract_id": "DCE.l2701",
                    "open_offset": "20",
                    "stop_offset": "10",
                    "profit_offset": "30",
                },
                engine_running=False,
            )
            self.assertTrue(res_add.ok)
            self.assertEqual(res_add.data["half_close_ratio"], "0.5")
            self.assertEqual(res_add.data["order_volume"], 0)

            # Soft-disable when position open
            target_cid = svc.symbols[0]["contract_id"]
            bridge = MockBridge(auto_fill=True)
            bridge.connect()
            bridge.seed_position(target_cid, "LONG", today_qty=1, avg_price="4000")
            acct = bridge.get_account()
            res_soft = svc.remove_symbol(target_cid, engine_running=False, latest_snapshot=acct)
            self.assertFalse(res_soft.ok)
            self.assertTrue(res_soft.data["soft_disabled"])
            self.assertFalse(svc.find_symbol(target_cid)["enabled"])

            # Physical delete when flat
            res_del = svc.remove_symbol("DCE.l2701", engine_running=False, latest_snapshot=acct)
            self.assertTrue(res_del.ok)
            self.assertIsNone(svc.find_symbol("DCE.l2701"))

    def test_account_service_gate_transitions_and_manual_commands(self) -> None:
        bridge = MockBridge(auto_fill=True, account_id="ACC-100")
        svc = AccountService(bridge)

        outcome = svc.check_account_connection(attempt_connect=True, blocking=True)
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.report.state, AccountConnectionState.CONNECTED)
        self.assertEqual(evaluate_start_gate(outcome.report).action, StartGateAction.ALLOW)

        # Partial & Disconnected -> ALLOWED under D09 (engine enters automatic prepare/recovery mode)
        rep_partial = AccountConnectionReport(
            state=AccountConnectionState.PARTIAL,
            account_connected=True,
            trading_ready=False,
            account_id="ACC-100",
            message="窗口未打开",
        )
        self.assertEqual(evaluate_start_gate(rep_partial).action, StartGateAction.ALLOW)

        rep_disc = AccountConnectionReport(
            state=AccountConnectionState.DISCONNECTED,
            account_connected=False,
            trading_ready=False,
            message="未启动",
        )
        self.assertEqual(evaluate_start_gate(rep_disc).action, StartGateAction.ALLOW)

        # Account mismatch -> strictly BLOCKED
        rep_mismatch = AccountConnectionReport(
            state=AccountConnectionState.ACCOUNT_MISMATCH,
            account_connected=False,
            trading_ready=False,
            message="账号不匹配",
        )
        self.assertEqual(evaluate_start_gate(rep_mismatch).action, StartGateAction.BLOCK)

        # Transition logging
        log_line, ev = detect_account_state_transition(AccountConnectionState.CONNECTED, rep_disc, "--")
        self.assertIn("DISCONNECTED", log_line or "")
        self.assertIsNotNone(ev)
        self.assertIn("断开", ev[1])

        # Manual close & watchlist sync
        bridge.seed_position("CFFEX.IF2701", "LONG", today_qty=2, avg_price="4000")
        res_close = svc.close_position("CFFEX.IF2701", "LONG", quantity=1)
        self.assertTrue(res_close.ok)
        res_sync = svc.sync_watchlist(["CFFEX.IF2701"])
        self.assertTrue(res_sync.ok)

        # Bridge failure returns structured error
        class _FailBridge(MockBridge):
            def connect(self) -> BridgeStatus:
                raise BridgeError("down")

        fail_svc = AccountService(_FailBridge())
        fail_out = fail_svc.fetch_snapshot()
        self.assertFalse(fail_out.ok)
        self.assertEqual(fail_out.report.state, AccountConnectionState.DISCONNECTED)
        self.assertEqual(
            evaluate_account_connection(bridge, status=bridge.get_status()).state, AccountConnectionState.CONNECTED
        )

    def test_rr10_and_rr11_state_path_isolation_by_bridge_and_unmanaged_symbol_switch_guard(self) -> None:
        from contracts import (
            DEFAULT_MOCK_STATE_FILE,
            DEFAULT_WH6_STATE_FILE,
            load_app_config,
            resolve_bridge_state_path,
        )
        from strategy_core.state import StateStore, default_symbol_state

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
                        "trade": {},
                        "symbols": [{"contract_id": "SHFE.rb2701", "wh6_code": "rb2701", "enabled": True}],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            # RR10: Default WH6 state_file isolates automatically when active bridge is mock
            svc_wh6 = WorkbenchConfigService(runtime_path, bridge_name="wh6")
            svc_mock = WorkbenchConfigService(runtime_path, bridge_name="mock")
            self.assertEqual(svc_wh6.state_file_path(), (root / DEFAULT_WH6_STATE_FILE).resolve())
            self.assertEqual(svc_mock.state_file_path(), (root / DEFAULT_MOCK_STATE_FILE).resolve())
            self.assertNotEqual(svc_wh6.state_file_path(), svc_mock.state_file_path())

            # Explicit custom temp path is still honored for tests
            custom_path = str(root / "custom_test_state.json")
            self.assertEqual(
                resolve_bridge_state_path({"state_file": custom_path}, "mock", base=root),
                Path(custom_path),
            )

            # RR11: Switching symbol list detects out-of-list positions / pending orders in BOTH StateStore and AccountSnapshot
            wh6_state = default_symbol_state()
            wh6_state["pending_order"] = {"order_id": "ORD-NIGHT-1", "status": "SUBMITTED"}
            StateStore(svc_wh6.state_file_path()).save({"CFFEX.IF2701": wh6_state})
            issues_state = svc_wh6.find_unmanaged_active_symbols()
            self.assertTrue(any("CFFEX.IF2701" in x for x in issues_state))

            # Even when state file is empty, live account snapshot holding out-of-list position is detected!
            mock_bridge = MockBridge(auto_fill=True)
            mock_bridge.connect()
            mock_bridge.seed_position("DCE.y2701", "LONG", today_qty=1, avg_price="8000")
            issues_acct = svc_mock.find_unmanaged_active_symbols(mock_bridge.get_account())
            self.assertTrue(any("DCE.y2701" in x for x in issues_acct))

            # Flat account & clean state allow switching cleanly
            clean_bridge = MockBridge(auto_fill=True)
            clean_bridge.connect()
            self.assertEqual(svc_mock.find_unmanaged_active_symbols(clean_bridge.get_account()), [])

    def test_clear_unknown_pending_orders_service_and_alert_banner(self) -> None:
        from contracts import BridgeStatus, DEFAULT_WH6_STATE_FILE
        from strategy_core.state import StateStore, default_symbol_state
        from workbench.view_state import derive_alert_banner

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
                        "trade": {},
                        "symbols": [{"contract_id": "SHFE.ru2705", "wh6_code": "ru2705", "enabled": True}],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            svc = WorkbenchConfigService(runtime_path, bridge_name="wh6")
            st = default_symbol_state()
            st["pending_order"] = {
                "client_order_id": "cid-unk-1",
                "status": "UNKNOWN",
                "send_state": "SEND_POSSIBLE",
            }
            StateStore(svc.state_file_path()).save({"SHFE.ru2705": st})

            saved = svc.load_saved_states()
            alert = derive_alert_banner(
                status=BridgeStatus(bridge_name="wh6", connected=True, ready=True),
                saved_states=saved,
                engine_running=False,
            )
            self.assertTrue(alert.visible)
            self.assertEqual(alert.runtime_state, "DEGRADED")
            self.assertTrue(alert.can_reconcile_now)
            self.assertFalse(alert.can_clear_unknown_orders)
            self.assertEqual(alert.unknown_contracts, ("SHFE.ru2705",))

            # Refused while strategy engine is running
            blocked = svc.clear_unknown_pending_orders(["SHFE.ru2705"], engine_running=True)
            self.assertFalse(blocked.ok)

            # Cleared when stopped
            cleared = svc.clear_unknown_pending_orders(["SHFE.ru2705"], engine_running=False)
            self.assertTrue(cleared.ok)
            reloaded = svc.load_saved_states()
            self.assertIsNone(reloaded["SHFE.ru2705"]["pending_order"])

            alert_after = derive_alert_banner(
                status=BridgeStatus(bridge_name="wh6", connected=True, ready=True),
                saved_states=reloaded,
                engine_running=False,
            )
            self.assertFalse(alert_after.can_clear_unknown_orders)


if __name__ == "__main__":
    unittest.main()
