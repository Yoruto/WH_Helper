"""Targeted regression tests for the 11 verified PDF audit fixes (2 P0 + 7 P1 + 2 P2)."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridges.wh6 import WH6Bridge
from bridges.wh6.guard import WH6SafetyError
from bridges.wh6.reader import _extract_table, _get_uia
from bridges.wh6.recovery import _MANUAL_AUTH_ERROR_CODES
from contracts import AccountSnapshot, BridgeError, Order, OrderStatus, Position
from release.build_portable import _is_forbidden_packaged_name
from strategy_core.market.market_data import CtpFeedConfig
from strategy_core.market.ctp_market import SubprocessCtpMarketClient
from strategy_core.market.ctp_worker import ctp_time_to_utc_z
from strategy_core.runtime.context_helpers import _roll_day_if_needed
from strategy_core.state import apply_order_fill_to_state, default_symbol_state, reconcile_symbol_state
from workbench.services.diagnostics_bundle import export_diagnostics_bundle


class _FakeEl:
    def __init__(self, ctype: int, name: str = "", children: list[_FakeEl] | None = None) -> None:
        self.CachedControlType = ctype
        self.CachedName = name
        self._children = children or []

    def GetCachedChildren(self):
        return _FakeArray(self._children) if self._children else None


class _FakeArray:
    def __init__(self, items: list[_FakeEl]) -> None:
        self._items = items
        self.Length = len(items)

    def GetElement(self, idx: int) -> _FakeEl:
        return self._items[idx]


class _FakeUia:
    UIA_HeaderControlTypeId = 1
    UIA_HeaderItemControlTypeId = 2
    UIA_ListItemControlTypeId = 3


class PdfAuditFixesTests(unittest.TestCase):
    def test_p0_extract_table_rejects_mismatched_column_count(self) -> None:
        uia = _FakeUia()
        header = _FakeEl(
            uia.UIA_HeaderControlTypeId,
            children=[
                _FakeEl(uia.UIA_HeaderItemControlTypeId, "合约"),
                _FakeEl(uia.UIA_HeaderItemControlTypeId, "合同号"),
            ],
        )
        bad_row = _FakeEl(
            uia.UIA_ListItemControlTypeId,
            children=[_FakeEl(0, "ag2702")],  # only 1 cell for 2 headers
        )
        table = _FakeEl(0, children=[header, bad_row])
        rows, complete = _extract_table(uia, table)
        self.assertIsNone(rows)
        self.assertFalse(complete)

    def test_p0_get_uia_uses_thread_local_and_initializes_com(self) -> None:
        clients: dict[int, object] = {}
        init_calls: list[int] = []

        def _fake_coinit(_flags: int) -> None:
            init_calls.append(threading.get_ident())

        def _fake_get_module(_dll: str):
            m = MagicMock()
            m.CUIAutomation = object()
            m.IUIAutomation = object()
            return m

        def _fake_create_object(_cls, interface=None):
            return object()

        with (
            patch("bridges.wh6.reader.comtypes.CoInitializeEx", side_effect=_fake_coinit),
            patch("bridges.wh6.reader.comtypes.client.GetModule", side_effect=_fake_get_module),
            patch("bridges.wh6.reader.comtypes.client.CreateObject", side_effect=_fake_create_object),
        ):

            def _worker() -> None:
                _uia, cli = _get_uia()
                clients[threading.get_ident()] = cli

            t1 = threading.Thread(target=_worker)
            t2 = threading.Thread(target=_worker)
            t1.start()
            t2.start()
            t1.join()
            t2.join()

        self.assertEqual(len(clients), 2)
        self.assertEqual(len(init_calls), 2)
        vals = list(clients.values())
        self.assertIsNot(vals[0], vals[1])

    def test_p1_late_non_terminal_order_preserved_when_new_pending_exists(self) -> None:
        st = default_symbol_state()
        st["pending_order"] = {
            "client_order_id": "new-pending-1",
            "order_id": "ORD-NEW-1",
            "effect": "OPEN",
            "direction": "LONG",
            "original_qty": 1,
            "send_state": "NATIVE_SEEN",
            "status": "SUBMITTED",
        }
        st["expired_pending_orders"] = [
            {
                "client_order_id": "old-expired-1",
                "order_id": None,
                "contract_id": "SHFE.rb2701",
                "effect": "OPEN",
                "direction": "LONG",
                "original_qty": 2,
                "filled_qty": 0,
                "applied_fill_qty": 0,
                "local_ttl_expiry": True,
                "baseline_order_ids": [],
                "trading_day": "2026-12-21",
                "target": {"direction": "LONG", "theory": "3500", "stop": "10", "profit": "20"},
            }
        ]
        acct = AccountSnapshot(
            captured_at="2026-12-21T14:30:00+08:00",
            equity=Decimal("1000000"),
            available=Decimal("900000"),
            risk_ratio=Decimal("0.10"),
            positions=[Position(contract="SHFE.rb2701", direction="LONG", today_qty=1, yesterday_qty=0, total_qty=1)],
            orders=[
                Order(
                    order_id="ORD-NEW-1",
                    contract="SHFE.rb2701",
                    side="BUY",
                    offset="OPEN",
                    quantity=1,
                    filled_quantity=0,
                    status=OrderStatus.SUBMITTED,
                ),
                Order(
                    order_id="ORD-LATE-PARTIAL",
                    client_order_id="old-expired-1",
                    contract="SHFE.rb2701",
                    side="BUY",
                    offset="OPEN",
                    quantity=2,
                    filled_quantity=1,
                    status=OrderStatus.PARTIAL,
                ),
            ],
            trades=[],
            extra={"positions_complete": True, "orders_complete": True, "stale": False},
        )
        warns = reconcile_symbol_state(st, "SHFE.rb2701", acct, trading_day="2026-12-21")
        self.assertTrue(any("PENDING_LATE_REBOUND:ORD-LATE-PARTIAL:PARTIAL" in w for w in warns))
        # Must NOT silently drop the still-active late partial order!
        self.assertEqual(len(st["expired_pending_orders"]), 1)
        kept = st["expired_pending_orders"][0]
        self.assertEqual(kept["order_id"], "ORD-LATE-PARTIAL")
        self.assertEqual(kept["filled_qty"], 1)
        self.assertTrue(st["day_stop"])

    def test_p1_last_open_target_cleared_on_close_drift_and_roll_day(self) -> None:
        # 1) Close to 0 clears last_open_target
        st = default_symbol_state()
        st["position"] = {
            "direction": "LONG",
            "target_max_qty": 1,
            "actual_qty": 1,
            "theory": "3500",
            "stop": "10",
            "profit": "20",
            "peak": "0",
            "protected": False,
            "half_stage": 0,
            "exit_target": None,
        }
        st["last_open_target"] = {"direction": "LONG", "theory": "3500", "stop": "10", "profit": "20"}
        apply_order_fill_to_state(
            st,
            contract_id="SHFE.rb2701",
            side="SELL",
            offset="CLOSE",
            filled_qty=1,
            trading_day="2026-12-21",
            trade_key="trd-close-all",
            update_position=True,
        )
        self.assertIsNone(st["position"])
        self.assertIsNone(st["last_open_target"])

        # 2) STATE_DRIFT_NO_POS clears last_open_target when no OPEN pending
        st2 = default_symbol_state()
        st2["position"] = {
            "direction": "LONG",
            "target_max_qty": 1,
            "actual_qty": 1,
            "theory": "3500",
            "stop": "10",
            "profit": "20",
            "peak": "0",
            "protected": False,
            "half_stage": 0,
            "exit_target": None,
        }
        st2["last_open_target"] = {"direction": "LONG", "theory": "3500", "stop": "10", "profit": "20"}
        reconcile_symbol_state(
            st2,
            "SHFE.rb2701",
            AccountSnapshot(
                captured_at="2026-12-21T14:30:00+08:00",
                positions=[],
                orders=[],
                extra={"positions_complete": True, "orders_complete": True, "stale": False, "captured_mono": 10.0},
            ),
            trading_day="2026-12-21",
        )
        # First absent frame keeps position & last_open_target pending confirmation.
        self.assertIsNotNone(st2["position"])
        self.assertIsNotNone(st2["last_open_target"])

        reconcile_symbol_state(
            st2,
            "SHFE.rb2701",
            AccountSnapshot(
                captured_at="2026-12-21T14:30:02+08:00",
                positions=[],
                orders=[],
                extra={"positions_complete": True, "orders_complete": True, "stale": False, "captured_mono": 12.0},
            ),
            trading_day="2026-12-21",
        )
        self.assertIsNone(st2["position"])
        self.assertIsNone(st2["last_open_target"])

        # 3) _roll_day_if_needed clears last_open_target when flat and no OPEN pending
        st3 = default_symbol_state()
        st3["trading_day"] = "2026-12-21"
        st3["last_open_target"] = {"direction": "LONG", "theory": "3500", "stop": "10", "profit": "20"}
        _roll_day_if_needed(st3, "2026-12-22", allow_reset=True)
        self.assertIsNone(st3["last_open_target"])

    def test_p1_login_failed_is_manual_auth_blocker_and_mismatch_uses_code(self) -> None:
        self.assertIn("E_WH6_LOGIN_FAILED", _MANUAL_AUTH_ERROR_CODES)

        # Even without Chinese substring "不匹配", structured code triggers E_WH6_ACCOUNT_MISMATCH
        bridge = WH6Bridge(pid=1234, auto_start_watchdog=False)
        with patch(
            "bridges.wh6.bridge.verify_simulation_process",
            side_effect=WH6SafetyError("account differs", code="E_WH6_ACCOUNT_MISMATCH"),
        ):
            with self.assertRaises(BridgeError) as ctx:
                bridge.connect()
            self.assertEqual(ctx.exception.code, "E_WH6_ACCOUNT_MISMATCH")

        # Conversely, arbitrary message containing "不匹配" WITHOUT mismatch code stays E_WH6_SAFETY
        bridge2 = WH6Bridge(pid=1234, auto_start_watchdog=False)
        with patch(
            "bridges.wh6.bridge.verify_simulation_process",
            side_effect=WH6SafetyError("窗口标题不匹配", code="E_WH6_NOT_SIMULATION"),
        ):
            with self.assertRaises(BridgeError) as ctx2:
                bridge2.connect()
            self.assertEqual(ctx2.exception.code, "E_WH6_SAFETY")

    def test_p1_ctp_market_spawn_oserror_schedules_reconnect(self) -> None:
        cfg = CtpFeedConfig(
            front_url="tcp://127.0.0.1:30011",
            broker_id="9999",
            front_profile_id="test",
            reconnect_backoff_seconds=(1.0, 2.0),
        )
        feed = SubprocessCtpMarketClient(cfg, boot_id="boot-test", clock_mono_ns=lambda: 100_000_000_000)
        with patch("strategy_core.market.ctp_market.subprocess.Popen", side_effect=OSError("spawn boom")):
            feed._spawn_worker_locked()
        self.assertEqual(feed._state, "RECONNECTING")
        self.assertIsNotNone(feed._next_reconnect_mono_ns)
        self.assertGreater(feed._next_reconnect_mono_ns, 100_000_000_000)

    def test_p1_ctp_worker_night_session_missing_action_day(self) -> None:
        res_night = ctp_time_to_utc_z("", "20261222", "21:05:10", 500)
        self.assertIsNotNone(res_night)
        assert res_night is not None
        self.assertTrue(res_night.endswith("Z"))

    def test_p1_portable_audit_blocks_release_creds_backups_and_alerts(self) -> None:
        self.assertTrue(_is_forbidden_packaged_name("wh6_credentials_release.json"))
        self.assertTrue(_is_forbidden_packaged_name("wh6_credentials_foo.json"))
        self.assertTrue(_is_forbidden_packaged_name("state.json.bak"))
        self.assertTrue(_is_forbidden_packaged_name("state.json.bak.1"))
        self.assertTrue(_is_forbidden_packaged_name("alerts.json"))
        self.assertTrue(_is_forbidden_packaged_name("dingtalk.json"))
        self.assertFalse(_is_forbidden_packaged_name("wh6_credentials.example.json"))
        self.assertFalse(_is_forbidden_packaged_name("runtime.json"))

    def test_p2_diagnostics_bundle_sanitizes_feed_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            out_zip = base / "diag.zip"
            export_diagnostics_bundle(
                out_zip,
                base_dir=base,
                config={},
                state_file=base / "state.json",
                diagnostics_rows=[],
                feed_status={
                    "state": "READY",
                    "last_stderr_tail": "password=SuperSecret123 token=abcdef",
                    "password": "my-real-password",
                },
            )
            with zipfile.ZipFile(out_zip) as zf:
                snap = json.loads(zf.read("diagnostics_snapshot.json").decode("utf-8"))
            serialized = json.dumps(snap["feed_status"], ensure_ascii=False)
            self.assertNotIn("SuperSecret123", serialized)
            self.assertNotIn("my-real-password", serialized)

    def test_p2_executor_fast_probe_passes_expected_account(self) -> None:
        src = (Path(__file__).resolve().parents[1] / "src" / "bridges" / "wh6" / "executor.py").read_text(
            encoding="utf-8"
        )
        self.assertIn("expected_account=self.expected_account", src)
        self.assertIn(
            "read_account_snapshot(\n                                ctx.pid,\n                                account_hwnd=ctx.account_hwnd,\n                                expected_account=self.expected_account,",
            src,
        )


if __name__ == "__main__":
    unittest.main()
