"""Regression tests for v0.3.1 M2 (R01, R07, R09, R20 snapshot dedup, R21, R25)."""

from __future__ import annotations

from decimal import Decimal
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from contracts import AccountSnapshot, Order, OrderStatus
from contracts.paths import load_app_config, save_runtime_config, save_trade_config
from strategy_core.execution.types import SendState
from strategy_core.state import StateStore, default_symbol_state, reconcile_symbol_state


def _acct(
    *,
    orders: list[Order] | None = None,
    positions_complete: bool = True,
    orders_complete: bool = True,
    trades_complete: bool = False,
    captured_mono: float | None = None,
    orders_filter_mode: str | None = None,
) -> AccountSnapshot:
    extra: dict = {
        "positions_complete": positions_complete,
        "orders_complete": orders_complete,
        "trades_complete": trades_complete,
    }
    if captured_mono is not None:
        extra["captured_mono"] = captured_mono
    if orders_filter_mode is not None:
        extra["orders_filter_mode"] = orders_filter_mode
    return AccountSnapshot(
        captured_at="2026-12-22T13:36:00+08:00",
        equity=Decimal("900000"),
        available=Decimal("850000"),
        risk_ratio=Decimal("0.05"),
        margin=Decimal("50000"),
        frozen_margin=Decimal("0"),
        positions=[],
        orders=orders if orders is not None else [],
        trades=None if not trades_complete else [],
        extra=extra,
    )


def _unconfirmed_open(*, submitted_at: float = 1000.0, baseline_empty: int = 0) -> dict:
    return {
        "client_order_id": "C-AU-1",
        "effect": "OPEN",
        "direction": "LONG",
        "original_qty": 1,
        "quantity": 1,
        "filled_qty": 0,
        "applied_fill_qty": 0,
        "baseline_order_ids": [],
        "baseline_empty_order_count": baseline_empty,
        "send_state": SendState.UNKNOWN.value,
        "status": "UNKNOWN",
        "submitted_at": submitted_at,
        "trading_day": "2026-12-22",
        "target": {"direction": "LONG", "quantity": 1, "theory": "620", "stop": "5", "profit": "15"},
    }


class V031M2AbsenceAndFilterTests(unittest.TestCase):
    """R01, R07, R09, R20."""

    def test_r01_vs_r07_empty_table_expires_but_visible_unnumbered_order_blocks_expiry(self) -> None:
        cid = "SHFE.au2702"

        # R01: two independent complete empty snapshots -> archive & 60s cooldown
        st_empty = default_symbol_state()
        st_empty["pending_order"] = _unconfirmed_open(submitted_at=1000.0, baseline_empty=0)
        w1 = reconcile_symbol_state(
            st_empty, cid, _acct(orders=[], captured_mono=10.0), trading_day="2026-12-22", now_ts=1020.0
        )
        self.assertIsNotNone(st_empty["pending_order"])
        self.assertEqual(st_empty["pending_order"]["ttl_absent_confirm_count"], 1)
        self.assertFalse(any(w.startswith("PENDING_TTL_EXPIRED:") for w in w1))

        w2 = reconcile_symbol_state(
            st_empty, cid, _acct(orders=[], captured_mono=13.0), trading_day="2026-12-22", now_ts=1023.0
        )
        self.assertIsNone(st_empty["pending_order"])
        self.assertTrue(any(w.startswith("PENDING_TTL_EXPIRED:") for w in w2))
        self.assertEqual(st_empty["ttl_open_cooldown_until"], 1083.0)

        # R07: visible unnumbered matching row -> NEVER increments absent count or expires
        st_vis = default_symbol_state()
        st_vis["pending_order"] = _unconfirmed_open(submitted_at=1000.0, baseline_empty=0)
        unnumbered = Order("", cid, "BUY", "OPEN", 1, 0, OrderStatus.SUBMITTED)
        wv1 = reconcile_symbol_state(
            st_vis, cid, _acct(orders=[unnumbered], captured_mono=10.0), trading_day="2026-12-22", now_ts=1020.0
        )
        wv2 = reconcile_symbol_state(
            st_vis, cid, _acct(orders=[unnumbered], captured_mono=13.0), trading_day="2026-12-22", now_ts=1023.0
        )
        self.assertIsNotNone(st_vis["pending_order"])
        self.assertEqual(st_vis["pending_order"]["ttl_absent_confirm_count"], 0)
        self.assertTrue(any(w.startswith("PENDING_UNNUMBERED_VISIBLE:") for w in wv1))
        self.assertFalse(any(w.startswith("PENDING_TTL_EXPIRED:") for w in wv2))

        # 3rd round: stable order_id arrives -> binds cleanly
        numbered = Order("O-AU-99", cid, "BUY", "OPEN", 1, 0, OrderStatus.SUBMITTED)
        reconcile_symbol_state(
            st_vis, cid, _acct(orders=[numbered], captured_mono=16.0), trading_day="2026-12-22", now_ts=1026.0
        )
        self.assertIsNotNone(st_vis["pending_order"])
        self.assertEqual(st_vis["pending_order"]["order_id"], "O-AU-99")

    def test_r07_continuity_interrupted_by_unnumbered_row_resets_counter(self) -> None:
        cid = "SHFE.au2702"
        st = default_symbol_state()
        st["pending_order"] = _unconfirmed_open(submitted_at=1000.0, baseline_empty=0)
        # 1st empty -> count 1
        reconcile_symbol_state(st, cid, _acct(orders=[], captured_mono=1.0), trading_day="2026-12-22", now_ts=1020.0)
        self.assertEqual(st["pending_order"]["ttl_absent_confirm_count"], 1)
        # unnumbered row appears -> resets to 0
        unnumbered = Order("", cid, "BUY", "OPEN", 1, 0, OrderStatus.SUBMITTED)
        reconcile_symbol_state(
            st, cid, _acct(orders=[unnumbered], captured_mono=2.0), trading_day="2026-12-22", now_ts=1023.0
        )
        self.assertEqual(st["pending_order"]["ttl_absent_confirm_count"], 0)
        # empty again -> count only 1, NOT expired
        reconcile_symbol_state(st, cid, _acct(orders=[], captured_mono=3.0), trading_day="2026-12-22", now_ts=1026.0)
        self.assertIsNotNone(st["pending_order"])
        self.assertEqual(st["pending_order"]["ttl_absent_confirm_count"], 1)

    def test_r09_non_all_orders_filter_mode_blocks_ttl_expiry(self) -> None:
        cid = "SHFE.au2702"
        for mode in ("CANCELABLE", "CANCELED", "UNKNOWN"):
            with self.subTest(mode=mode):
                st = default_symbol_state()
                st["pending_order"] = _unconfirmed_open(submitted_at=1000.0, baseline_empty=0)
                w1 = reconcile_symbol_state(
                    st,
                    cid,
                    _acct(orders=[], captured_mono=10.0, orders_filter_mode=mode),
                    trading_day="2026-12-22",
                    now_ts=1020.0,
                )
                w2 = reconcile_symbol_state(
                    st,
                    cid,
                    _acct(orders=[], captured_mono=13.0, orders_filter_mode=mode),
                    trading_day="2026-12-22",
                    now_ts=1023.0,
                )
                self.assertIsNotNone(st["pending_order"])
                self.assertEqual(st["pending_order"]["ttl_absent_confirm_count"], 0)
                self.assertTrue(any(w.startswith("ORDERS_FILTER_NOT_ALL:") for w in w1))
                self.assertFalse(any(w.startswith("PENDING_TTL_EXPIRED:") for w in w2))

    def test_r20_same_captured_mono_snapshot_counts_only_once(self) -> None:
        cid = "SHFE.au2702"
        st = default_symbol_state()
        st["pending_order"] = _unconfirmed_open(submitted_at=1000.0, baseline_empty=0)
        snap = _acct(orders=[], captured_mono=42.5)
        reconcile_symbol_state(st, cid, snap, trading_day="2026-12-22", now_ts=1020.0)
        self.assertEqual(st["pending_order"]["ttl_absent_confirm_count"], 1)
        # Re-consuming the EXACT same snapshot must NOT count as a 2nd independent confirmation
        reconcile_symbol_state(st, cid, snap, trading_day="2026-12-22", now_ts=1025.0)
        self.assertIsNotNone(st["pending_order"])
        self.assertEqual(st["pending_order"]["ttl_absent_confirm_count"], 1)
        # New snapshot with distinct captured_mono completes the 2nd confirmation
        snap2 = _acct(orders=[], captured_mono=45.5)
        reconcile_symbol_state(st, cid, snap2, trading_day="2026-12-22", now_ts=1028.0)
        self.assertIsNone(st["pending_order"])


class V031M2StoppedReconcileTests(unittest.TestCase):
    """R21: stopped immediate reconcile persists intermediate absent confirm via save_if_dirty."""

    def test_r21_three_stopped_reconciles_persist_first_confirm_and_resolve_on_second(self) -> None:
        from bridges.mock import MockBridge
        from PySide6.QtWidgets import QApplication
        from workbench import StrategyWorkbench

        app = QApplication.instance() or QApplication([])
        del app
        cid = "SHFE.ru2705"

        class _CountingSnapBridge(MockBridge):
            def __init__(self) -> None:
                super().__init__(auto_fill=False)
                self._mono = 100.0

            def get_account(self) -> AccountSnapshot:
                self._mono += 10.0
                return _acct(orders=[], captured_mono=self._mono)

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            cfg_path = Path(tmp) / "runtime.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "bridge": "mock",
                        "state_file": str(state_path),
                        "trade": {"max_daily_orders": 20},
                        "symbols": [
                            {
                                "contract_id": cid,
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
            st = default_symbol_state()
            st["trading_day"] = "2026-12-22"
            st["pending_order"] = _unconfirmed_open(submitted_at=1.0, baseline_empty=0)
            StateStore(state_path).save({cid: st})

            bridge = _CountingSnapBridge()
            bridge.connect()
            win = StrategyWorkbench(config_path=cfg_path, bridge=bridge, auto_refresh_ms=0)
            try:
                # 1st click: intermediate absent count=1 MUST be persisted on disk
                self.assertTrue(win.trigger_immediate_reconcile())
                disk1 = StateStore(state_path).load()
                self.assertIsNotNone(disk1[cid]["pending_order"])
                self.assertEqual(disk1[cid]["pending_order"]["ttl_absent_confirm_count"], 1)

                # 2nd click (after reload): resolves & archives
                self.assertTrue(win.trigger_immediate_reconcile())
                disk2 = StateStore(state_path).load()
                self.assertIsNone(disk2[cid]["pending_order"])
                self.assertEqual(len(disk2[cid].get("expired_pending_orders") or []), 1)

                # 3rd click: idempotent
                self.assertTrue(win.trigger_immediate_reconcile())
                disk3 = StateStore(state_path).load()
                self.assertIsNone(disk3[cid]["pending_order"])
                self.assertEqual(len(disk3[cid].get("expired_pending_orders") or []), 1)
            finally:
                win.close()

    def test_reconcile_pending_orders_once_guards_completeness_errors_and_isolation(self) -> None:
        from unittest.mock import patch

        from strategy_core.runtime import reconcile_pending_orders_once

        class _RecordingBridge:
            def __init__(self) -> None:
                self.calls: list[tuple[list[str], bool]] = []

            def notify_core_reconciled(
                self,
                *,
                resolved_contracts: list[str] | tuple[str, ...] = (),
                has_remaining_unknown: bool = False,
            ) -> None:
                self.calls.append((list(resolved_contracts), bool(has_remaining_unknown)))

        cid_pending = "SHFE.ru2705"
        cid_idle = "SHFE.ag2702"
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            bridge = _RecordingBridge()

            # 1) None / incomplete / stale snapshots are rejected before touching disk or bridge
            stale_snap = AccountSnapshot(
                captured_at="2026-12-22T13:36:00+08:00",
                positions=[],
                orders=[],
                trades=[],
                extra={"positions_complete": True, "orders_complete": True, "stale": True},
            )
            for bad_snap in (
                None,
                _acct(orders=[], positions_complete=False),
                _acct(orders=[], orders_complete=False),
                stale_snap,
            ):
                res = reconcile_pending_orders_once(state_path, bad_snap, now_ts=1000.0, bridge=bridge)
                self.assertFalse(res.ok)
                self.assertEqual(res.error_stage, "snapshot")
            self.assertEqual(bridge.calls, [])

            # 2) Corrupted state file fails cleanly without overwriting original bytes
            corrupt_text = "{invalid json"
            state_path.write_text(corrupt_text, encoding="utf-8")
            res_load = reconcile_pending_orders_once(state_path, _acct(orders=[]), now_ts=1000.0, bridge=bridge)
            self.assertFalse(res_load.ok)
            self.assertEqual(res_load.error_stage, "load")
            self.assertEqual(state_path.read_text(encoding="utf-8"), corrupt_text)
            self.assertEqual(bridge.calls, [])

            # 3) Save failure returns error_stage="save" and NEVER notifies bridge
            st_pending = default_symbol_state()
            st_pending["trading_day"] = "2026-12-22"
            st_pending["pending_order"] = _unconfirmed_open(submitted_at=1.0, baseline_empty=0)
            st_idle = default_symbol_state()
            st_idle["trading_day"] = "2026-12-21"
            st_idle["position"] = {"direction": "LONG", "qty": 2, "actual_qty": 2, "today_qty": 2, "yesterday_qty": 0}
            StateStore(state_path).save({cid_pending: st_pending, cid_idle: st_idle})

            with patch.object(StateStore, "save_if_dirty", side_effect=OSError("disk full")):
                res_save = reconcile_pending_orders_once(
                    state_path,
                    _acct(orders=[], captured_mono=200.0),
                    now_ts=1000.0,
                    bridge=bridge,
                )
            self.assertFalse(res_save.ok)
            self.assertEqual(res_save.error_stage, "save")
            self.assertTrue(res_save.dirty)
            self.assertEqual(bridge.calls, [])

            # 4) Contracts without pending_order stay untouched; confirmed working order clears unknown flag
            st_confirmed = default_symbol_state()
            st_confirmed["trading_day"] = "2026-12-22"
            st_confirmed["pending_order"] = {
                "child_order_id": "c-known",
                "client_order_id": "c-known",
                "order_id": "ORD-123",
                "native_id": "ORD-123",
                "local_order_id": "ORD-123",
                "contract_id": cid_pending,
                "effect": "OPEN",
                "direction": "LONG",
                "original_qty": 1,
                "filled_qty": 0,
                "reported_fill_qty": 0,
                "send_state": SendState.CALL_RETURNED.value,
                "broker_state": "ALIVE",
                "terminal_confirmed": False,
                "submitted_at": 10.0,
                "status": "SUBMITTED",
            }
            StateStore(state_path).save({cid_pending: st_confirmed, cid_idle: st_idle})
            working_order = Order(
                order_id="ORD-123",
                contract=cid_pending,
                side="BUY",
                offset="OPEN",
                quantity=1,
                filled_quantity=0,
                status=OrderStatus.SUBMITTED,
            )
            res_known = reconcile_pending_orders_once(
                state_path,
                _acct(orders=[working_order], captured_mono=300.0),
                now_ts=1000.0,
                bridge=bridge,
            )
            self.assertTrue(res_known.ok)
            self.assertFalse(res_known.has_remaining_unknown)
            self.assertEqual(res_known.states[cid_idle]["trading_day"], "2026-12-21")
            self.assertEqual(res_known.states[cid_idle]["position"]["actual_qty"], 2)
            self.assertEqual(bridge.calls[-1], ([], False))

            # 5) Second clean run with no state diff sets dirty=False and skips save_if_dirty
            with patch.object(StateStore, "save_if_dirty", side_effect=AssertionError("should not write when clean")):
                res_clean = reconcile_pending_orders_once(
                    state_path,
                    _acct(orders=[working_order], captured_mono=310.0),
                    now_ts=1005.0,
                    bridge=bridge,
                )
            self.assertTrue(res_clean.ok)
            self.assertFalse(res_clean.dirty)


class V031M2MixedConfigTests(unittest.TestCase):
    """R25: mixed trade_file + inline runtime.trade override preserves saved value across restart & runtime save."""

    def test_r25_mixed_config_save_restart_and_runtime_save_keep_20(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "config"
            cfg_dir.mkdir()
            (cfg_dir / "trade.json").write_text(
                json.dumps({"max_daily_orders": 200, "max_volume": 10}, ensure_ascii=False),
                encoding="utf-8",
            )
            (cfg_dir / "symbols.json").write_text(
                json.dumps({"symbols": []}, ensure_ascii=False),
                encoding="utf-8",
            )
            runtime_path = cfg_dir / "runtime.json"
            runtime_path.write_text(
                json.dumps(
                    {
                        "bridge": "wh6",
                        "trade_file": "config/trade.json",
                        "symbols_file": "config/symbols.json",
                        "trade": {"max_daily_orders": 80},
                        "bridges": {"wh6": {"exe_path": ""}},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            loaded = load_app_config(runtime_path)
            self.assertEqual(loaded.config["trade"]["max_daily_orders"], 80)

            updated = dict(loaded.config["trade"])
            updated["max_daily_orders"] = 20
            save_trade_config(loaded, updated)

            # After restart
            reloaded = load_app_config(runtime_path)
            self.assertEqual(reloaded.config["trade"]["max_daily_orders"], 20)

            # After unrelated runtime save (e.g. exe_path auto-discovery)
            reloaded.config["bridges"]["wh6"]["exe_path"] = "C:/mock/mytrader_wh.exe"
            save_runtime_config(reloaded)

            reloaded2 = load_app_config(runtime_path)
            self.assertEqual(reloaded2.config["trade"]["max_daily_orders"], 20)
            self.assertEqual(reloaded2.config["bridges"]["wh6"]["exe_path"], "C:/mock/mytrader_wh.exe")


if __name__ == "__main__":
    unittest.main()
