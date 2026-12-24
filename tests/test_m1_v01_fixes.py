"""M1 regression tests covering V01-FIX-01, V01-FIX-02, V01-FIX-03, V01-FIX-05, and V01-FIX-06."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bridges.mock import MockBridge
from bridges.wh6 import RecoveryConfig, WH6Bridge
from bridges.wh6.executor import (
    ExecutionResult as WH6ExecResult,
    OrderIntent as WH6OrderIntent,
    WH6Executor,
    build_order_baseline,
)
from bridges.wh6.guard import WH6AccountProbe, WH6ProcessInfo, WH6SafetyError
from bridges.wh6.reader import AccountSnapshot as WH6RawSnapshot
from bridges.wh6.ui_tree import DialogObservation
from contracts import (
    AccountConnectionReport,
    AccountConnectionState,
    AccountSnapshot,
    BridgeError,
    BridgeStatus,
    ExecutionResult,
    Order,
    OrderIntent,
    OrderStatus,
    Position,
)
from strategy_core.market.ctp_adapter import snapshot_to_dsv_tick
from strategy_core.market.ctp_worker import _copy_depth_payload
from strategy_core.market.market_data import normalize_ctp_depth
from strategy_core.runtime import MultiSymbolRunner, build_market_context, run_once
from strategy_core.scheduling import SessionWindow, resolve_session_window
from strategy_core.state import StateStore, default_symbol_state, reconcile_symbol_state
from workbench.services import AccountService, StartGateAction, evaluate_start_gate
from workbench.view_state import derive_alert_banner, derive_diagnostics_rows

_BJ = timezone(timedelta(hours=8))
_BEIJING = _BJ


def _fake_proc(pid: int = 4001, masked_account: str = "1234****78") -> WH6ProcessInfo:
    return WH6ProcessInfo(
        pid=pid,
        exe_path=r"D:\wh6模拟版\mytrader_wh.exe",
        main_hwnd=1000 + pid,
        wh6_version="6.8.964",
        masked_account=masked_account,
        caption=f"文华财经wh6(模拟版) {masked_account}",
    )


def _raw_snap(
    orders: list[dict[str, str]] | None,
    *,
    positions: list[dict[str, str]] | None = None,
    pid: int = 4001,
    masked_account: str = "1234****78",
) -> WH6RawSnapshot:
    return WH6RawSnapshot(
        captured_at="2026-12-18T10:00:00+08:00",
        process=_fake_proc(pid, masked_account=masked_account),
        account_hwnd=2000,
        account_window_minimized=False,
        current_contract="rb2701",
        funds={
            "equity": Decimal("1000000"),
            "available": Decimal("850000"),
            "risk_ratio": Decimal("0.15"),
        },
        positions=[] if positions is None else positions,
        orders=orders,
        trades=[],
    )


def _make_quote(
    contract_id: str,
    last: float,
    *,
    day_high: float | None = None,
    day_low: float | None = None,
    open_price: float | None = None,
    time_str: str = "10:00:00",
    day: str = "20261218",
    tick_size: str = "1",
):
    exch, sym = contract_id.split(".", 1)
    raw = {
        "InstrumentID": sym,
        "ExchangeID": exch,
        "ActionDay": day,
        "TradingDay": day,
        "UpdateTime": time_str,
        "UpdateMillisec": 0,
        "LastPrice": last,
        "BidPrice1": last - 1.0,
        "AskPrice1": last + 1.0,
        "HighestPrice": day_high if day_high is not None else last + 20.0,
        "LowestPrice": day_low if day_low is not None else last - 20.0,
        "UpperLimitPrice": last + 500.0,
        "LowerLimitPrice": last - 500.0,
    }
    if open_price is not None:
        raw["OpenPrice"] = open_price
    return normalize_ctp_depth(
        raw,
        contract_id=contract_id,
        source_epoch=1,
        recv_seq=1,
        received_mono_ns=time.monotonic_ns(),
        tick_size=tick_size,
        source_time_utc=f"{day[:4]}-{day[4:6]}-{day[6:8]}T{time_str}+08:00",
    )


class _ScriptedFeed:
    def __init__(self, batches: list[list]) -> None:
        self._batches = list(batches)

    def start(self, contracts) -> None:
        return None

    def poll_supervision(self) -> None:
        return None

    def drain_snapshots(self) -> list:
        return self._batches.pop(0) if self._batches else []

    def status(self) -> dict:
        return {"state": "SUBSCRIBED"}

    def close(self) -> None:
        return None


class V01Fix01AccountGateAndLockTests(unittest.TestCase):
    """V01-FIX-01: trading_ready gate, first-confirmed account binding, lock safety & manual-op lock."""

    def test_first_confirmed_account_binding_blocks_silent_account_switch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bridge = WH6Bridge(
                pid=4001,
                credentials_file=str(Path(tmp) / "no_creds.json"),
                expected_account=None,
                auto_start_watchdog=False,
            )
            # First confirmed account binds automatically
            with patch(
                "bridges.wh6.bridge.inspect_wh6_account_connection",
                return_value=WH6AccountProbe(
                    process_running=True,
                    account_logged_in=True,
                    account_matched=True,
                    simulation_verified=True,
                    pid=4001,
                    masked_account="151****896",
                    account_window_open=True,
                    equity=Decimal("500000"),
                    available=Decimal("450000"),
                    risk_ratio=Decimal("0.10"),
                ),
            ):
                snap = AccountSnapshot(
                    captured_at="2026-12-18T10:00:00+08:00",
                    equity=Decimal("500000"),
                    available=Decimal("450000"),
                    risk_ratio=Decimal("0.10"),
                    positions=[],
                    orders=[],
                )
                rep1 = bridge.check_account_connection(snapshot=snap)
            self.assertEqual(rep1.state, AccountConnectionState.CONNECTED)
            self.assertEqual(bridge._resolve_expected_account(), "151****896")

            # Subsequent probe receives expected_account='151****896' and flags mismatch on another account
            seen_expected: list[str | None] = []

            def _fake_inspect(pid, *, expected_account=None):
                seen_expected.append(expected_account)
                return WH6AccountProbe(
                    process_running=True,
                    account_logged_in=True,
                    account_matched=False,
                    simulation_verified=True,
                    pid=4001,
                    masked_account="999****000",
                    expected_account=expected_account,
                    message="账号不匹配",
                )

            with patch("bridges.wh6.bridge.inspect_wh6_account_connection", side_effect=_fake_inspect):
                rep2 = bridge.check_account_connection(snapshot=snap)
            self.assertEqual(seen_expected, ["151****896"])
            self.assertEqual(rep2.state, AccountConnectionState.ACCOUNT_MISMATCH)
            self.assertFalse(rep2.trading_ready)

    def test_check_account_connection_does_not_clear_process_while_ui_lock_held(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bridge = WH6Bridge(
                pid=4002,
                credentials_file=str(Path(tmp) / "no_creds.json"),
                auto_start_watchdog=False,
            )
            bridge._bind_process(_fake_proc(4002))
            lock_acquired = threading.Event()
            release_lock = threading.Event()

            def _holder() -> None:
                with bridge._ui_lock:
                    lock_acquired.set()
                    release_lock.wait(timeout=2.0)

            t = threading.Thread(target=_holder, daemon=True)
            t.start()
            self.assertTrue(lock_acquired.wait(timeout=1.0))
            try:
                with patch(
                    "bridges.wh6.bridge.inspect_wh6_account_connection",
                    return_value=WH6AccountProbe(
                        process_running=False,
                        account_logged_in=False,
                        account_matched=False,
                        simulation_verified=False,
                        message="probe transient miss",
                    ),
                ):
                    rep = bridge.check_account_connection()
                self.assertEqual(rep.state, AccountConnectionState.DISCONNECTED)
                # Bound process/executor must NOT be ripped out while UI lock is held by an active op
                self.assertIsNotNone(bridge._process)
                self.assertIsNotNone(bridge._executor)
            finally:
                release_lock.set()
                t.join(timeout=2.0)

    def test_account_service_blocks_manual_ops_while_engine_running(self) -> None:
        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        bridge.seed_position("SHFE.rb2701", "LONG", today_qty=2, avg_price="3500")
        svc = AccountService(bridge)

        res_close = svc.close_position("SHFE.rb2701", "LONG", quantity=1, engine_running=True)
        self.assertFalse(res_close.ok)
        self.assertIn("策略运行期间", res_close.message)
        self.assertEqual(len(bridge.submitted_intents), 0)

        res_cancel = svc.cancel_order("ORD-1", engine_running=True)
        self.assertFalse(res_cancel.ok)
        self.assertIn("策略运行期间", res_cancel.message)

    def test_cli_runner_blocks_partial_trading_not_ready_account(self) -> None:
        from scripts import run_wh6_sim

        class _PartialBridge(MockBridge):
            def get_account(self) -> AccountSnapshot:
                return AccountSnapshot(
                    captured_at="2026-12-18T10:00:00+08:00",
                    equity=Decimal("500000"),
                    available=Decimal("450000"),
                    risk_ratio=None,
                    positions=[],
                    orders=[],
                )

        partial_bridge = _PartialBridge()
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "cfg.json"
            cfg_path.write_text(
                json.dumps({"bridge": "mock", "symbols": [], "trade": {}}),
                encoding="utf-8",
            )
            with (
                patch.object(sys, "argv", ["run_wh6_sim.py", "--config", str(cfg_path), "--seconds", "0.1"]),
                patch.object(run_wh6_sim, "create_bridge", return_value=partial_bridge),
            ):
                rc = run_wh6_sim.main()
        self.assertEqual(rc, 2)


class V01Fix02OrderMatchingAndBaselineTests(unittest.TestCase):
    """V01-FIX-02: never match historical orders when order_id is absent; tight S06 baseline."""

    def test_reconcile_never_binds_historical_order_and_requires_unique_new_evidence(self) -> None:
        old_order = Order(
            order_id="HIST-001",
            contract="SHFE.rb2701",
            side="BUY",
            offset="OPEN",
            quantity=1,
            filled_quantity=1,
            status=OrderStatus.FILLED,
            price=Decimal("3500"),
        )
        # 1) Without baseline_order_ids -> NEVER bind HIST-001
        st_no_base = default_symbol_state()
        st_no_base["pending_order"] = {
            "client_order_id": "cli-1",
            "order_id": None,
            "contract_id": "SHFE.rb2701",
            "effect": "OPEN",
            "direction": "LONG",
            "original_qty": 1,
            "send_state": "UNKNOWN",
            "trading_day": "2026-12-18",
        }
        acct_hist = AccountSnapshot(
            captured_at="2026-12-18T10:00:00+08:00",
            equity=Decimal("1000000"),
            available=Decimal("850000"),
            risk_ratio=Decimal("0.1"),
            positions=[],
            orders=[old_order],
        )
        warns = reconcile_symbol_state(st_no_base, "SHFE.rb2701", acct_hist, trading_day="2026-12-18")
        self.assertIsNotNone(st_no_base["pending_order"])
        self.assertIsNone(st_no_base["pending_order"]["order_id"])
        self.assertTrue(any(w.startswith("PENDING_UNCONFIRMED:") for w in warns))

        # 2) With baseline_order_ids containing HIST-001 -> HIST-001 is ignored
        st_with_base = default_symbol_state()
        st_with_base["pending_order"] = {
            "client_order_id": "cli-2",
            "order_id": None,
            "contract_id": "SHFE.rb2701",
            "effect": "OPEN",
            "direction": "LONG",
            "original_qty": 1,
            "price_type": "LIMIT",
            "limit_price": "3500",
            "send_state": "UNKNOWN",
            "trading_day": "2026-12-18",
            "baseline_order_ids": ["HIST-001"],
        }
        reconcile_symbol_state(st_with_base, "SHFE.rb2701", acct_hist, trading_day="2026-12-18")
        self.assertIsNone(st_with_base["pending_order"]["order_id"])

        # 3) Two ambiguous new orders -> NEVER guess candidates[-1], flag PENDING_AMBIGUOUS
        new_a = Order(
            order_id="NEW-001",
            contract="SHFE.rb2701",
            side="BUY",
            offset="OPEN",
            quantity=1,
            filled_quantity=0,
            status=OrderStatus.SUBMITTED,
            price=Decimal("3500"),
        )
        new_b = Order(
            order_id="NEW-002",
            contract="SHFE.rb2701",
            side="BUY",
            offset="OPEN",
            quantity=1,
            filled_quantity=0,
            status=OrderStatus.SUBMITTED,
            price=Decimal("3500"),
        )
        acct_ambig = AccountSnapshot(
            captured_at="2026-12-18T10:00:05+08:00",
            equity=Decimal("1000000"),
            available=Decimal("850000"),
            risk_ratio=Decimal("0.1"),
            positions=[],
            orders=[old_order, new_a, new_b],
        )
        warns_ambig = reconcile_symbol_state(st_with_base, "SHFE.rb2701", acct_ambig, trading_day="2026-12-18")
        self.assertTrue(any(w.startswith("PENDING_AMBIGUOUS:") for w in warns_ambig))
        self.assertIsNone(st_with_base["pending_order"]["order_id"])

        # 4) Cross-day order must NOT be bound
        acct_unique = AccountSnapshot(
            captured_at="2026-12-19T10:00:05+08:00",
            equity=Decimal("1000000"),
            available=Decimal("850000"),
            risk_ratio=Decimal("0.1"),
            positions=[],
            orders=[old_order, new_a],
        )
        reconcile_symbol_state(st_with_base, "SHFE.rb2701", acct_unique, trading_day="2026-12-19")
        self.assertIsNone(st_with_base["pending_order"]["order_id"])

        # 5) Same trading day + unique new matching order -> binds cleanly!
        reconcile_symbol_state(st_with_base, "SHFE.rb2701", acct_unique, trading_day="2026-12-18")
        self.assertEqual(st_with_base["pending_order"]["order_id"], "NEW-001")
        self.assertEqual(st_with_base["pending_order"]["send_state"], "NATIVE_SEEN")

    def test_executor_reconcile_after_submit_rejects_ambiguous_candidates(self) -> None:
        executor = WH6Executor(pid=4001)
        intent = WH6OrderIntent(contract="rb2701", action="BUY_OPEN", lots=1, price_mode="LIMIT", price="3500")
        before = [{"合同号": "OLD-1", "合约": "rb2701", "买卖": "买", "开平": "开", "委托量": "1", "状态": "全成"}]
        after_ambig = _raw_snap(
            [
                before[0],
                {"合同号": "NEW-1", "合约": "rb2701", "买卖": "买", "开平": "开", "委托量": "1", "状态": "全挂"},
                {"合同号": "NEW-2", "合约": "rb2701", "买卖": "买", "开平": "开", "委托量": "1", "状态": "全挂"},
            ]
        )
        with (
            patch("bridges.wh6.executor.collect_dialogs", return_value=[]),
            patch("bridges.wh6.executor.read_account_snapshot", return_value=after_ambig),
            patch("bridges.wh6.executor.time.sleep"),
        ):
            res = executor.reconcile_after_submit(
                4001, 2000, "rb2701", before, timeout=1.0, intent=intent, baseline=build_order_baseline(before)
            )
        self.assertEqual(res, "UNKNOWN_AMBIGUOUS")


class V01Fix03SendBoundaryPersistenceAndPauseUITests(unittest.TestCase):
    """V01-FIX-03: pre-boundary atomic persistence, positive not-sent whitelist, pause banner & resume."""

    def test_core_persists_send_possible_before_s07_and_aborts_if_save_fails(self) -> None:
        session = SessionWindow(
            trading_day="2026-12-18",
            session_open="2026-12-18T09:00:00+08:00",
            session_close="2026-12-18T15:00:00+08:00",
            is_opening_session=True,
            force_close_at_end=True,
        )
        spec = {
            "contract_id": "SHFE.rb2701",
            "tick_size": "1",
            "multiplier": "10",
            "open_offset": "20",
            "stop_offset": "10",
            "profit_offset": "30",
            "order_volume": 1,
        }
        settings = {
            "block_trading_breaks": False,
            "geometry_filter_enabled": False,
            "morning_open_gap_block_enabled": False,
        }
        quote = _make_quote("SHFE.rb2701", 3520.0, day_high=3520.0, day_low=3500.0)
        account = AccountSnapshot(
            captured_at="2026-12-18T10:00:00+08:00",
            equity=Decimal("1000000"),
            available=Decimal("850000"),
            risk_ratio=Decimal("0.15"),
            positions=[],
            orders=[
                Order(
                    order_id="BASE-1",
                    contract="SHFE.rb2701",
                    side="BUY",
                    offset="OPEN",
                    quantity=1,
                    filled_quantity=1,
                    status=OrderStatus.FILLED,
                )
            ],
        )

        # Case 1: Crash / post-boundary uncertain BridgeError -> SEND_POSSIBLE persisted BEFORE submit & kept as UNKNOWN
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.json")
            st = default_symbol_state()
            all_states = {"SHFE.rb2701": st}
            disk_state_during_submit: dict = {}

            class _PostBoundaryCrashBridge(MockBridge):
                def submit_order(
                    self,
                    intent: OrderIntent,
                    *,
                    before_send_boundary=None,
                    check_execution_allowed=None,
                ) -> ExecutionResult:
                    del check_execution_allowed
                    if before_send_boundary is not None:
                        before_send_boundary({"known_ids": ["BASE-1"], "unassigned_counts": {}})
                    disk_state_during_submit.update(store.load())
                    raise BridgeError("越过发送边界后窗口异常关闭", code="E_WH6_SEND_UNCERTAIN", send_possible=True)

            bridge = _PostBoundaryCrashBridge()
            bridge.connect()
            out, res = run_once(
                state=st,
                snapshot=quote,
                account=account,
                frame={"wall_time": "2026-12-18T10:00:00+08:00"},
                spec=spec,
                settings=settings,
                bridge=bridge,
                session_window=session,
                contract_id="SHFE.rb2701",
                store=store,
                all_states=all_states,
            )
            # Disk ALREADY held SEND_POSSIBLE + S06 baseline before crash
            pre_pending = disk_state_during_submit["SHFE.rb2701"]["pending_order"]
            self.assertEqual(pre_pending["send_state"], "SEND_POSSIBLE")
            self.assertEqual(pre_pending["baseline_order_ids"], ["BASE-1"])

            # Outcome is UNKNOWN (never REJECTED!) and pending_order stays on disk blocking duplicate entry
            assert res is not None
            self.assertEqual(res.status, OrderStatus.UNKNOWN)
            self.assertEqual(st["pending_order"]["send_state"], "UNKNOWN")
            self.assertEqual(store.load()["SHFE.rb2701"]["pending_order"]["send_state"], "UNKNOWN")

        # Case 2: StateStore save fails before S07 -> trade button is NEVER clicked!
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.json")
            st = default_symbol_state()
            all_states = {"SHFE.rb2701": st}
            clicked = []

            class _CheckNoClickBridge(MockBridge):
                def submit_order(
                    self,
                    intent: OrderIntent,
                    *,
                    before_send_boundary=None,
                    check_execution_allowed=None,
                ) -> ExecutionResult:
                    del check_execution_allowed
                    if before_send_boundary is not None:
                        before_send_boundary({"known_ids": [], "unassigned_counts": {}})
                    clicked.append(intent)
                    return super().submit_order(intent)

            bridge = _CheckNoClickBridge()
            bridge.connect()
            with patch.object(store, "save", side_effect=OSError("disk full")):
                _out, res = run_once(
                    state=st,
                    snapshot=quote,
                    account=account,
                    frame={"wall_time": "2026-12-18T10:00:00+08:00"},
                    spec=spec,
                    settings=settings,
                    bridge=bridge,
                    session_window=session,
                    contract_id="SHFE.rb2701",
                    store=store,
                    all_states=all_states,
                )
            self.assertEqual(clicked, [])
            assert res is not None
            self.assertEqual(res.status, OrderStatus.REJECTED)
            self.assertEqual(res.raw_details.get("error_code"), "E_STATE_PERSIST_FAILED")
            self.assertIsNone(st["pending_order"])

    def test_executor_missing_confirm_dialog_returns_unknown_not_rejected(self) -> None:
        executor = WH6Executor(pid=4001)
        intent = WH6OrderIntent(contract="rb2701", action="BUY_OPEN", lots=1, price_mode="LIMIT", price="3500")
        early_snap = _raw_snap([])
        s06_snap = _raw_snap(
            [{"合同号": "EXT-1", "合约": "rb2701", "买卖": "买", "开平": "开", "委托量": "1", "状态": "全成"}]
        )
        boundary_baselines: list[dict] = []

        clock = {"t": 0.0}

        def _fake_sleep(dt: float = 0.0) -> None:
            clock["t"] += max(0.5, float(dt))

        with (
            patch.object(executor, "_prepare", return_value=(4001, 2000, early_snap)),
            patch.object(executor, "set_contract", return_value="rb2701"),
            patch.object(executor, "set_lots"),
            patch.object(executor, "set_limit_price"),
            patch.object(executor, "_read_contract_edit_text", return_value="rb2701"),
            patch.object(executor, "_read_lots_edit_text", return_value="1"),
            patch.object(executor, "_read_price_edit_text", return_value="3500"),
            patch("bridges.wh6.executor._is_window_usable", return_value=True),
            patch("bridges.wh6.executor._find_child_by_aid", return_value=7777),
            patch("bridges.wh6.executor._focus_child_by_click"),
            patch("bridges.wh6.executor.read_account_snapshot", return_value=s06_snap),
            patch("bridges.wh6.executor.collect_dialogs", return_value=[]),
            patch("bridges.wh6.executor.time.sleep", side_effect=_fake_sleep),
            patch("bridges.wh6.executor.time.monotonic", side_effect=lambda: clock["t"]),
        ):
            res = executor._submit_order_locked(
                intent,
                before_send_boundary=lambda b: boundary_baselines.append(b),
            )
        # S06 captured EXT-1 (not early_snap's empty list!)
        self.assertEqual(boundary_baselines[0]["known_ids"], ["EXT-1"])
        self.assertFalse(res.ok)
        self.assertFalse(res.definitely_not_sent)
        self.assertEqual(res.reason, "UNKNOWN_NO_CONFIRM_DIALOG")
        self.assertEqual(WH6Bridge._map_execution_status(res), OrderStatus.UNKNOWN)

    def test_workbench_pause_alert_banner_resume_and_running_manual_lock(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6.QtWidgets import QApplication
            from workbench import StrategyWorkbench
        except ImportError:
            self.skipTest("PySide6 is not installed")
            return
        app = QApplication.instance() or QApplication([])

        class _PausableMockBridge(MockBridge):
            def __init__(self) -> None:
                super().__init__(auto_fill=True)
                self.paused = True
                self.reconcile_required = True
                self.in_flight_uncertain = True
                self.paused_reason = "操作超时隔离，请人工核对"

            def get_status(self) -> BridgeStatus:
                base = super().get_status()
                return BridgeStatus(
                    connected=base.connected,
                    ready=base.ready and not self.paused,
                    bridge_name=base.bridge_name,
                    account_id=base.account_id,
                    account_connected=base.account_connected,
                    dry_run=base.dry_run,
                    message=self.paused_reason if self.paused else base.message,
                    details={
                        **base.details,
                        "watchdog": {
                            "paused": self.paused,
                            "requires_manual": self.paused,
                            "auth_blocked": self.paused,
                            "reconcile_required": self.reconcile_required,
                            "in_flight_uncertain": self.in_flight_uncertain,
                            "paused_reason": self.paused_reason if self.paused else None,
                        },
                    },
                )

            def check_account_connection(self, *, snapshot=None):
                if self.paused:
                    return AccountConnectionReport(
                        state=AccountConnectionState.UNHEALTHY,
                        account_connected=True,
                        trading_ready=False,
                        account_id=self.account_id,
                        message=self.paused_reason,
                        details={"auth_blocked": True},
                    )
                return super().check_account_connection(snapshot=snapshot)

            def confirm_reconciled(self, *, snapshot=None, note: str = ""):
                snap = snapshot or self.get_account()
                self.reconcile_required = False
                self.in_flight_uncertain = False
                return snap

            def reset_recovery_pause(self) -> None:
                if self.reconcile_required:
                    raise BridgeError("must reconcile first", code="E_RECONCILE_REQUIRED")
                self.paused = False
                self.paused_reason = ""

        from contracts import load_app_config

        cfg_src = Path(__file__).resolve().parents[1] / "config" / "runtime.json"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_cfg = Path(tmp) / "symbols_sim.json"
            cfg = load_app_config(cfg_src).config
            cfg["state_file"] = str(Path(tmp) / "state.json")
            tmp_cfg.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

            bridge = _PausableMockBridge()
            bridge.connect()
            win = StrategyWorkbench(
                config_path=tmp_cfg,
                bridge=bridge,
                market_feed=_ScriptedFeed([]),
                auto_refresh_ms=0,
            )
            try:
                # 1) Alert bar is explicitly visible with resume button when Bridge is paused
                self.assertFalse(win.alert_bar.isHidden())
                self.assertFalse(win.resume_pause_btn.isHidden())
                self.assertEqual(win.alert_bar.property("level"), "error")
                self.assertFalse(win.start_engine(interactive=False))

                # 2) Operator-confirmed reconcile & resume clears pause & hides error banner
                ok = win.reconcile_and_resume_pause(interactive=False)
                app.processEvents()
                self.assertTrue(ok)
                self.assertFalse(bridge.paused)
                self.assertTrue(win.alert_bar.isHidden())

                # 3) Starting strategy locks manual close & cancel buttons
                self.assertTrue(win.start_engine(interactive=False))
                app.processEvents()
                self.assertFalse(win.close_selected_btn.isEnabled())
                self.assertFalse(win.cancel_selected_btn.isEnabled())

                # 4) UNTRACKED_POS warning surfaces in alert_bar
                first_cid = win.config["symbols"][0]["contract_id"]
                win._on_tick_events(
                    [
                        {
                            "contract_id": first_cid,
                            "last": "4000",
                            "outcome": {
                                "decision": {"reason": "HOLD_PROTECT"},
                                "warnings": [f"UNTRACKED_POS:{first_cid}:1"],
                            },
                            "exec_result": None,
                        }
                    ]
                )
                app.processEvents()
                self.assertFalse(win.alert_bar.isHidden())
                alert_text = win._header_bar.alert_label.text()
                self.assertIn("[W101]", alert_text)
                self.assertIn("未托管持仓", alert_text)
            finally:
                win.stop_engine()
                win.close()
                app.processEvents()


class V01Fix05AndFix06RiskRefreshAndInputsTests(unittest.TestCase):
    """V01-FIX-05 (risk refresh & no None->'0' masking) + V01-FIX-06 (OpenPrice, expiry, SHFE close)."""

    def test_build_market_context_preserves_none_and_auto_sizing_refuses_missing_margin(self) -> None:
        snap = AccountSnapshot(
            captured_at="2026-12-18T10:00:00+08:00",
            equity=Decimal("1000000"),
            available=Decimal("850000"),
            risk_ratio=Decimal("0.15"),
            margin=None,
            frozen_margin=None,
            positions=[],
            orders=[],
        )
        ctx = build_market_context(
            snap,
            {"last": "3525", "day_high": "3525", "day_low": "3500"},
            session_open="2026-12-18T09:00:00+08:00",
            session_close="2026-12-18T15:00:00+08:00",
            multiplier="10",
        )
        self.assertIsNone(ctx["margin"])
        self.assertIsNone(ctx["frozen_margin"])

        # Auto-sizing (order_volume=0) must NOT fabricate 0 margin/frozen_margin
        st = default_symbol_state()
        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        out, res = run_once(
            state=st,
            snapshot=_make_quote("SHFE.rb2701", 3520.0, day_high=3520.0, day_low=3500.0),
            account=snap,
            frame={"wall_time": "2026-12-18T10:00:00+08:00"},
            spec={
                "contract_id": "SHFE.rb2701",
                "tick_size": "1",
                "multiplier": "10",
                "open_offset": "20",
                "stop_offset": "10",
                "profit_offset": "30",
                "order_volume": 0,
            },
            settings={
                "block_trading_breaks": False,
                "geometry_filter_enabled": False,
                "morning_open_gap_block_enabled": False,
            },
            bridge=bridge,
            session_window=SessionWindow(
                trading_day="2026-12-18",
                session_open="2026-12-18T09:00:00+08:00",
                session_close="2026-12-18T15:00:00+08:00",
                is_opening_session=True,
                force_close_at_end=True,
            ),
            contract_id="SHFE.rb2701",
        )
        self.assertEqual(out["decision"]["reason"], "FUNDS_UNAVAILABLE")
        self.assertIsNone(res)

        # Missing risk_ratio blocks new entry even with fixed order_volume=1
        snap_no_risk = AccountSnapshot(
            captured_at="2026-12-18T10:00:00+08:00",
            equity=Decimal("1000000"),
            available=Decimal("850000"),
            risk_ratio=None,
            positions=[],
            orders=[],
        )
        out2, res2 = run_once(
            state=default_symbol_state(),
            snapshot=_make_quote("SHFE.rb2701", 3520.0, day_high=3520.0, day_low=3500.0),
            account=snap_no_risk,
            frame={"wall_time": "2026-12-18T10:00:00+08:00"},
            spec={
                "contract_id": "SHFE.rb2701",
                "tick_size": "1",
                "multiplier": "10",
                "open_offset": "20",
                "stop_offset": "10",
                "profit_offset": "30",
                "order_volume": 1,
            },
            settings={
                "block_trading_breaks": False,
                "geometry_filter_enabled": False,
                "morning_open_gap_block_enabled": False,
            },
            bridge=bridge,
            session_window=SessionWindow(
                trading_day="2026-12-18",
                session_open="2026-12-18T09:00:00+08:00",
                session_close="2026-12-18T15:00:00+08:00",
                is_opening_session=True,
                force_close_at_end=True,
            ),
            contract_id="SHFE.rb2701",
        )
        self.assertEqual(out2["decision"]["reason"], "ACCOUNT_NOT_READY")
        self.assertIsNone(res2)

    def test_multisymbol_refreshes_account_defers_unconfirmed_entry_and_prioritizes_exits(self) -> None:
        class _CountingUnconfirmedBridge(MockBridge):
            def __init__(self) -> None:
                super().__init__(auto_fill=False)
                self.get_account_calls = 0

            def get_account(self) -> AccountSnapshot:
                self.get_account_calls += 1
                snap = super().get_account()
                # Simulate delayed broker visibility: hide freshly submitted OPEN orders from account.orders
                return AccountSnapshot(
                    captured_at=snap.captured_at,
                    equity=snap.equity,
                    available=snap.available,
                    risk_ratio=snap.risk_ratio,
                    margin=snap.margin,
                    frozen_margin=snap.frozen_margin,
                    positions=snap.positions,
                    orders=[],
                    trades=[],
                )

        bridge = _CountingUnconfirmedBridge()
        bridge.connect()
        bridge.seed_position("SHFE.au2702", "LONG", today_qty=1, avg_price="600")

        symbols = [
            {
                "contract_id": "SHFE.rb2701",
                "tick_size": "1",
                "multiplier": "10",
                "open_offset": "20",
                "stop_offset": "10",
                "profit_offset": "30",
                "order_volume": 1,
            },
            {
                "contract_id": "DCE.y2701",
                "tick_size": "1",
                "multiplier": "10",
                "open_offset": "20",
                "stop_offset": "10",
                "profit_offset": "30",
                "order_volume": 1,
            },
            {
                "contract_id": "SHFE.au2702",
                "tick_size": "1",
                "multiplier": "1000",
                "open_offset": "20",
                "stop_offset": "10",
                "profit_offset": "30",
                "order_volume": 1,
            },
        ]
        # Note batch order places flat rb2701 & y2701 BEFORE open position au2702
        batch = [
            _make_quote("SHFE.rb2701", 3520.0, day_high=3520.0, day_low=3500.0),
            _make_quote("DCE.y2701", 8020.0, day_high=8020.0, day_low=8000.0),
            _make_quote("SHFE.au2702", 585.0, day_high=605.0, day_low=585.0),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            runner = MultiSymbolRunner(
                symbols=symbols,
                settings={
                    "block_trading_breaks": False,
                    "geometry_filter_enabled": False,
                    "morning_open_gap_block_enabled": False,
                },
                bridge=bridge,
                market_feed=_ScriptedFeed([batch]),
                state_path=str(Path(tmp) / "state.json"),
            )
            runner.state_by_symbol["SHFE.au2702"]["position"] = {
                "direction": "LONG",
                "owned": 1,
                "theory": "600",
                "stop": "10",
                "profit": "30",
                "peak": "0",
                "protected": False,
                "half_stage": 0,
                "exit_target": None,
                "entry_kind": "NORMAL_ENTRY",
            }
            events = runner.step(now=datetime(2026, 12, 18, 10, 0, tzinfo=_BJ))

        # 1) Open position stop-loss (SHFE.au2702) was prioritized FIRST
        self.assertEqual(events[0]["contract_id"], "SHFE.au2702")
        self.assertEqual(events[0]["outcome"]["decision"]["reason"], "STOP_LOSS")
        # 2) Account refreshed before flat symbol entry (initial + after au2702 close + after rb2701 open >= 3)
        self.assertGreaterEqual(bridge.get_account_calls, 3)
        # 3) First flat symbol rb2701 submitted OPEN; under D08 worst-case occupancy is bounded so unrelated y2701 is NOT globally frozen
        by_cid = {ev["contract_id"]: ev for ev in events}
        self.assertEqual(by_cid["SHFE.rb2701"]["outcome"]["decision"]["reason"], "NORMAL_ENTRY")
        self.assertEqual(by_cid["DCE.y2701"]["outcome"]["decision"]["reason"], "NORMAL_ENTRY")
        self.assertIsNotNone(by_cid["DCE.y2701"]["exec_result"])

    def test_ctp_open_price_and_expiry_date_inputs_and_wh6_close_collapse(self) -> None:
        # 1) CTP OpenPrice end-to-end propagation -> morning gap check works without MORNING_OPEN_PRICE_UNAVAILABLE
        depth_obj = SimpleNamespace(
            InstrumentID="rb2701",
            ExchangeID="SHFE",
            ActionDay="20261218",
            TradingDay="20261218",
            UpdateTime="09:00:15",
            UpdateMillisec=0,
            LastPrice=3520.0,
            OpenPrice=3520.0,
            HighestPrice=3522.0,
            LowestPrice=3500.0,
            BidPrice1=3519.0,
            AskPrice1=3520.0,
            BidVolume1=10,
            AskVolume1=10,
            LowerLimitPrice=3200.0,
            UpperLimitPrice=3800.0,
            Volume=100,
            Turnover=1000000.0,
            OpenInterest=5000,
        )
        raw = _copy_depth_payload(depth_obj)
        self.assertEqual(raw["OpenPrice"], 3520.0)
        snap_q = normalize_ctp_depth(
            raw,
            contract_id="SHFE.rb2701",
            source_epoch=1,
            recv_seq=1,
            received_mono_ns=time.monotonic_ns(),
            tick_size="1",
            source_time_utc="2026-12-18T09:00:15+08:00",
        )
        self.assertEqual(snap_q.open, "3520")
        tick = snapshot_to_dsv_tick(snap_q)
        self.assertEqual(tick["open"], "3520")

        bridge = MockBridge(auto_fill=True)
        bridge.connect()
        session = SessionWindow(
            trading_day="2026-12-18",
            session_open="2026-12-18T09:00:00+08:00",
            session_close="2026-12-18T15:00:00+08:00",
            is_opening_session=True,
            force_close_at_end=True,
        )
        spec_base = {
            "contract_id": "SHFE.rb2701",
            "tick_size": "1",
            "multiplier": "10",
            "open_offset": "20",
            "stop_offset": "10",
            "profit_offset": "30",
            "order_volume": 1,
            "expiry_date": "2027-01-15",
        }
        out_ok, _res_ok = run_once(
            state=default_symbol_state(),
            snapshot=snap_q,
            account=bridge.get_account(),
            frame={"wall_time": "2026-12-18T09:00:15+08:00"},
            spec=spec_base,
            settings={
                "block_trading_breaks": False,
                "geometry_filter_enabled": False,
                "no_open_after_open": False,
                "first_minute_jump_block_enabled": False,
                "first_minute_hysteresis_enabled": False,
                "morning_open_gap_block_enabled": True,
                "morning_open_gap_ratio": "0.03",
                "min_days_to_expiry": 5,
            },
            bridge=bridge,
            session_window=session,
            contract_id="SHFE.rb2701",
        )
        self.assertEqual(out_ok["decision"]["reason"], "NORMAL_ENTRY")

        # 2) expiry_date within min_days_to_expiry -> EXPIRY_ENTRY_BLOCK
        spec_near_exp = dict(spec_base, expiry_date="2026-12-21")
        out_exp, res_exp = run_once(
            state=default_symbol_state(),
            snapshot=snap_q,
            account=bridge.get_account(),
            frame={"wall_time": "2026-12-18T09:00:15+08:00"},
            spec=spec_near_exp,
            settings={
                "block_trading_breaks": False,
                "geometry_filter_enabled": False,
                "no_open_after_open": False,
                "morning_open_gap_block_enabled": False,
                "min_days_to_expiry": 5,
            },
            bridge=bridge,
            session_window=session,
            contract_id="SHFE.rb2701",
        )
        self.assertEqual(out_exp["decision"]["reason"], "EXPIRY_ENTRY_BLOCK")
        self.assertEqual(out_exp["decision"]["days_to_expiry"], 3)
        self.assertIsNone(res_exp)

        # 3) SHFE/INE close on terminal-default single-button bridge collapses split today+yesterday into 1 order
        class _TerminalDefaultCloseBridge(MockBridge):
            supports_explicit_close_offset = False

        wh6_like = _TerminalDefaultCloseBridge(auto_fill=True)
        wh6_like.connect()
        wh6_like.seed_position("SHFE.ru2701", "LONG", today_qty=1, yesterday_qty=1, avg_price="15000")
        st_ru = default_symbol_state()
        st_ru["position"] = {
            "direction": "LONG",
            "owned": 2,
            "theory": "15000",
            "stop": "50",
            "profit": "100",
            "peak": "0",
            "protected": False,
            "half_stage": 0,
            "exit_target": None,
            "entry_kind": "NORMAL_ENTRY",
        }
        out_cls, _res_cls = run_once(
            state=st_ru,
            snapshot=_make_quote("SHFE.ru2701", 14900.0, day_high=15050.0, day_low=14900.0),
            account=wh6_like.get_account(),
            frame={"wall_time": "2026-12-18T10:00:00+08:00"},
            spec={
                "contract_id": "SHFE.ru2701",
                "tick_size": "5",
                "multiplier": "10",
                "open_offset": "120",
                "stop_offset": "50",
                "profit_offset": "100",
                "order_volume": 2,
            },
            settings={"block_trading_breaks": False},
            bridge=wh6_like,
            session_window=session,
            contract_id="SHFE.ru2701",
        )
        self.assertEqual(out_cls["decision"]["reason"], "STOP_LOSS")
        self.assertEqual(len(wh6_like.submitted_intents), 1)
        self.assertEqual(wh6_like.submitted_intents[0].offset, "CLOSE")
        self.assertEqual(wh6_like.submitted_intents[0].quantity, 2)

        # 4) Diagnostics rows flag missing expiry_date when min_days_to_expiry > 0
        diag = dict(
            derive_diagnostics_rows(
                status=bridge.get_status(),
                report=None,
                config={"trade": {"min_days_to_expiry": 5}, "symbols": [{"contract_id": "SHFE.ru2701"}]},
                calendar_diagnostic="OK",
                last_feed_status={"state": "STOPPED"},
            )
        )
        self.assertIn("SHFE.ru2701", diag["策略输入完整性"])

        # 5) Stopped-with-position alert banner reminds user protection is OFF
        stopped_alert = derive_alert_banner(
            status=bridge.get_status(),
            snapshot=AccountSnapshot(
                captured_at="2026-12-18T10:00:00+08:00",
                equity=Decimal("1000000"),
                available=Decimal("850000"),
                risk_ratio=Decimal("0.15"),
                positions=[
                    Position(contract="SHFE.ru2701", direction="LONG", today_qty=1, yesterday_qty=0, total_qty=1)
                ],
                orders=[],
            ),
            engine_running=False,
        )
        self.assertTrue(stopped_alert.visible)
        self.assertIn("无自动止损/止盈保护", stopped_alert.text)


class ReviewRemediationCoreAndRuntimeTests(unittest.TestCase):
    """Directed regressions RR05, RR06, RR09 (R06-d persist failure, R06-e CTP stderr)."""

    def test_rr05_cancel_pre_save_failure_blocks_click_and_uncertain_cancel_survives_restart_without_recancel(
        self,
    ) -> None:
        from strategy_core.execution.types import BrokerOrderState, CancelStatus, SendState

        session = resolve_session_window("SHFE.rb2701", datetime(2026, 12, 18, 10, 0, 0, tzinfo=_BEIJING))
        spec = {
            "contract_id": "SHFE.rb2701",
            "tick_size": "1",
            "multiplier": "10",
            "open_offset": "20",
            "stop_offset": "10",
            "profit_offset": "30",
            "order_volume": 3,
        }

        class _CancelTrackedBridge(MockBridge):
            def __init__(self, responses: list[ExecutionResult]) -> None:
                super().__init__(auto_fill=False)
                self.responses = list(responses)
                self.cancel_calls: list[str] = []

            def cancel_order(
                self, order_id: str, *, before_cancel_boundary=None, check_execution_allowed=None
            ) -> ExecutionResult:
                if check_execution_allowed is not None:
                    allowed, reason = check_execution_allowed()
                    if not allowed:
                        return ExecutionResult(
                            False,
                            OrderStatus.REJECTED,
                            f"INTENT_EXPIRED:{reason}",
                            order_id=order_id,
                            raw_details={"definitely_not_sent": True},
                        )
                if before_cancel_boundary is not None:
                    before_cancel_boundary()
                self.cancel_calls.append(order_id)
                return self.responses.pop(0)

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.json")
            st = default_symbol_state()
            st["pending_order"] = {
                "child_order_id": "cid-c1",
                "client_order_id": "cid-c1",
                "order_id": "ORD-C1",
                "native_id": "ORD-C1",
                "local_order_id": "ORD-C1",
                "contract_id": "SHFE.rb2701",
                "effect": "OPEN",
                "direction": "LONG",
                "original_qty": 3,
                "filled_qty": 1,
                "reported_fill_qty": 1,
                "send_state": SendState.NATIVE_SEEN.value,
                "broker_state": BrokerOrderState.ALIVE.value,
                "terminal_confirmed": False,
                "submitted_at": time.time() - 120.0,
                "cancel_attempts": 0,
                "cancel_attempt": 0,
                "last_cancel_at": 0.0,
                "status": OrderStatus.PARTIAL.value,
                "trading_day": session.trading_day,
                "target": {"direction": "LONG", "theory": "3500", "stop": "10", "profit": "30"},
            }
            all_states = {"SHFE.rb2701": st}
            acct_partial = AccountSnapshot(
                captured_at="2026-12-18T10:00:00+08:00",
                equity=Decimal("1000000"),
                available=Decimal("850000"),
                risk_ratio=Decimal("0.15"),
                positions=[
                    Position(contract="SHFE.rb2701", direction="LONG", today_qty=1, yesterday_qty=0, total_qty=1)
                ],
                orders=[
                    Order(
                        order_id="ORD-C1",
                        contract="SHFE.rb2701",
                        side="BUY",
                        offset="OPEN",
                        quantity=3,
                        filled_quantity=1,
                        status=OrderStatus.PARTIAL,
                    )
                ],
            )
            bridge = _CancelTrackedBridge(
                [
                    ExecutionResult(
                        ok=False,
                        status=OrderStatus.UNKNOWN,
                        reason="UNKNOWN_CANCEL_UNVERIFIED",
                        order_id="ORD-C1",
                        raw_details={"cancel_state": "UNKNOWN", "filled_quantity": 1, "definitely_not_sent": False},
                    )
                ]
            )

            # (a) Pre-cancel store.save failure -> 0 cancel clicks, cancel_attempts stays 0
            with patch.object(store, "save", side_effect=OSError("disk full")):
                _out_fail, res_fail = run_once(
                    state=st,
                    snapshot=_make_quote("SHFE.rb2701", 3500.0),
                    account=acct_partial,
                    frame={"wall_time": "2026-12-18T10:00:00+08:00"},
                    spec=spec,
                    settings={"pending_cancel_seconds": 60, "block_trading_breaks": False},
                    bridge=bridge,
                    session_window=session,
                    contract_id="SHFE.rb2701",
                    store=store,
                    all_states=all_states,
                )
            self.assertEqual(bridge.cancel_calls, [])
            self.assertEqual(st["pending_order"]["cancel_attempts"], 0)
            self.assertIsNone(st["pending_order"].get("cancel_status"))
            self.assertIsNotNone(res_fail)

            # (b) Cancel crosses boundary & returns UNKNOWN -> persisted with cancel_status=UNKNOWN; restart does NOT blindly re-cancel
            _out_unk, _res_unk = run_once(
                state=st,
                snapshot=_make_quote("SHFE.rb2701", 3500.0),
                account=acct_partial,
                frame={"wall_time": "2026-12-18T10:00:01+08:00"},
                spec=spec,
                settings={"pending_cancel_seconds": 60, "block_trading_breaks": False},
                bridge=bridge,
                session_window=session,
                contract_id="SHFE.rb2701",
                store=store,
                all_states=all_states,
            )
            self.assertEqual(bridge.cancel_calls, ["ORD-C1"])
            reloaded = store.load()["SHFE.rb2701"]
            self.assertEqual(reloaded["pending_order"]["cancel_status"], CancelStatus.UNKNOWN.value)
            reloaded["pending_order"]["last_cancel_at"] = 0.0

            # Next run after restart with fresh snapshot confirming order is STILL PARTIAL/ALIVE and cooldown elapsed:
            # V0.2 B03 allows retrying cancel on the same native ID (never blind during SEND_POSSIBLE/missing snapshot).
            bridge.responses.append(
                ExecutionResult(
                    ok=False,
                    status=OrderStatus.UNKNOWN,
                    order_id="ORD-C1",
                    reason="CANCEL_RETRY_UNKNOWN",
                    raw_details={"cancel_state": "UNKNOWN"},
                )
            )
            out_retry, res_retry = run_once(
                state=reloaded,
                snapshot=_make_quote("SHFE.rb2701", 3500.0),
                account=acct_partial,
                frame={"wall_time": "2026-12-18T10:00:20+08:00"},
                spec=spec,
                settings={"pending_cancel_seconds": 60, "block_trading_breaks": False},
                bridge=bridge,
                session_window=session,
                contract_id="SHFE.rb2701",
                store=store,
                all_states={"SHFE.rb2701": reloaded},
            )
            self.assertEqual(bridge.cancel_calls, ["ORD-C1", "ORD-C1"])
            self.assertIsNotNone(res_retry)
            self.assertEqual(out_retry["decision"]["reason"], "PENDING_TIMEOUT_CANCEL")

            # (c) Late terminal CANCELED with cumulative filled_quantity=2 -> reconciles cleanly without duplicating fills
            acct_late = AccountSnapshot(
                captured_at="2026-12-18T10:00:30+08:00",
                equity=Decimal("1000000"),
                available=Decimal("850000"),
                risk_ratio=Decimal("0.15"),
                positions=[
                    Position(contract="SHFE.rb2701", direction="LONG", today_qty=2, yesterday_qty=0, total_qty=2)
                ],
                orders=[
                    Order(
                        order_id="ORD-C1",
                        contract="SHFE.rb2701",
                        side="BUY",
                        offset="OPEN",
                        quantity=3,
                        filled_quantity=2,
                        status=OrderStatus.CANCELED,
                    )
                ],
            )
            run_once(
                state=reloaded,
                snapshot=_make_quote("SHFE.rb2701", 3500.0),
                account=acct_late,
                frame={"wall_time": "2026-12-18T10:00:30+08:00"},
                spec=spec,
                settings={"pending_cancel_seconds": 60, "block_trading_breaks": False},
                bridge=bridge,
                session_window=session,
                contract_id="SHFE.rb2701",
                store=store,
                all_states={"SHFE.rb2701": reloaded},
            )
            self.assertIsNone(reloaded["pending_order"])
            self.assertEqual(reloaded["position"]["actual_qty"], 2)
            self.assertEqual(sum(f["quantity"] for f in reloaded["fills"]), 2)

    def test_rr06_stop_strategy_blocks_all_automatic_open_close_scheduled_cancel_and_split_legs(self) -> None:
        from strategy_core.execution.types import BrokerOrderState, SendState

        session = resolve_session_window("SHFE.rb2701", datetime(2026, 12, 18, 10, 0, 0, tzinfo=_BEIJING))
        spec = {
            "contract_id": "SHFE.rb2701",
            "tick_size": "1",
            "multiplier": "10",
            "open_offset": "20",
            "stop_offset": "10",
            "profit_offset": "30",
            "order_volume": 2,
        }
        stopped = lambda: (False, "STRATEGY_STOPPED")

        # (a) Tick STOP_LOSS close blocked when stopped
        bridge_sl = MockBridge(auto_fill=True)
        bridge_sl.connect()
        bridge_sl.seed_position("SHFE.rb2701", "LONG", today_qty=2, avg_price="3500")
        st_sl = default_symbol_state()
        st_sl["position"] = {
            "direction": "LONG",
            "owned": 2,
            "theory": "3500",
            "stop": "10",
            "profit": "30",
            "peak": "0",
            "protected": False,
            "half_stage": 0,
            "exit_target": None,
            "entry_kind": "NORMAL_ENTRY",
        }
        out_sl, res_sl = run_once(
            state=st_sl,
            snapshot=_make_quote("SHFE.rb2701", 3480.0, day_high=3510.0, day_low=3480.0),
            account=bridge_sl.get_account(),
            frame={"wall_time": "2026-12-18T10:00:00+08:00"},
            spec=spec,
            settings={"block_trading_breaks": False},
            bridge=bridge_sl,
            session_window=session,
            contract_id="SHFE.rb2701",
            check_execution_allowed=stopped,
        )
        self.assertIsNone(res_sl)
        self.assertEqual(bridge_sl.submitted_intents, [])
        self.assertTrue(out_sl["decision"]["reason"].startswith("EXECUTION_STOPPED:"))
        self.assertIsNone(st_sl["position"]["exit_target"])

        # (b) No-tick due_contracts SCHEDULED_CLOSE blocked in MultiSymbolRunner.step()
        bridge_sc = MockBridge(auto_fill=True)
        bridge_sc.connect()
        bridge_sc.seed_position("SHFE.rb2701", "LONG", today_qty=2, avg_price="3500")
        with tempfile.TemporaryDirectory() as tmp:
            runner = MultiSymbolRunner(
                symbols=[spec],
                settings={"block_trading_breaks": False, "close_before_seconds": 20},
                bridge=bridge_sc,
                market_feed=_ScriptedFeed([]),
                state_path=str(Path(tmp) / "state.json"),
                check_execution_allowed=stopped,
            )
            runner.state_by_symbol["SHFE.rb2701"]["position"] = dict(st_sl["position"])
            # 14:59:50 is inside scheduled close window (15:00:00 close, 20s before)
            runner.step(now=datetime(2026, 12, 18, 14, 59, 50, tzinfo=_BEIJING))
        self.assertEqual(bridge_sc.submitted_intents, [])

        # (c) Auto-cancel blocked when stopped while keeping pending_order for reconciliation
        bridge_c = MockBridge(auto_fill=False)
        bridge_c.connect()
        cancel_calls: list[str] = []
        bridge_c.cancel_order = lambda oid, **kw: cancel_calls.append(oid)  # type: ignore[method-assign]
        st_c = default_symbol_state()
        st_c["pending_order"] = {
            "child_order_id": "cid-stop-c",
            "client_order_id": "cid-stop-c",
            "order_id": "ORD-STOP-C",
            "native_id": "ORD-STOP-C",
            "local_order_id": "ORD-STOP-C",
            "contract_id": "SHFE.rb2701",
            "effect": "OPEN",
            "direction": "LONG",
            "original_qty": 1,
            "filled_qty": 0,
            "reported_fill_qty": 0,
            "send_state": SendState.NATIVE_SEEN.value,
            "broker_state": BrokerOrderState.ALIVE.value,
            "terminal_confirmed": False,
            "submitted_at": time.time() - 120.0,
            "cancel_attempts": 0,
            "cancel_attempt": 0,
            "last_cancel_at": 0.0,
            "status": OrderStatus.SUBMITTED.value,
            "trading_day": session.trading_day,
        }
        acct_c = AccountSnapshot(
            captured_at="2026-12-18T10:00:00+08:00",
            equity=Decimal("1000000"),
            available=Decimal("850000"),
            risk_ratio=Decimal("0.15"),
            positions=[],
            orders=[
                Order(
                    order_id="ORD-STOP-C",
                    contract="SHFE.rb2701",
                    side="BUY",
                    offset="OPEN",
                    quantity=1,
                    filled_quantity=0,
                    status=OrderStatus.SUBMITTED,
                )
            ],
        )
        out_c, res_c = run_once(
            state=st_c,
            snapshot=_make_quote("SHFE.rb2701", 3500.0),
            account=acct_c,
            frame={"wall_time": "2026-12-18T10:00:00+08:00"},
            spec=spec,
            settings={"pending_cancel_seconds": 60, "block_trading_breaks": False},
            bridge=bridge_c,
            session_window=session,
            contract_id="SHFE.rb2701",
            check_execution_allowed=stopped,
        )
        self.assertIsNone(res_c)
        self.assertEqual(cancel_calls, [])
        self.assertEqual(out_c["decision"]["cancel_blocked"], "STRATEGY_STOPPED")
        self.assertIsNotNone(st_c["pending_order"])

        # (d) Split-leg close stops cleanly after leg 1 when user clicks Stop during leg 1
        allow_flag = {"ok": True}

        class _SplitStopBridge(MockBridge):
            supports_explicit_close_offset = True

            def submit_order(
                self,
                intent: OrderIntent,
                *,
                before_send_boundary=None,
                check_execution_allowed=None,
            ) -> ExecutionResult:
                res = super().submit_order(
                    intent,
                    before_send_boundary=before_send_boundary,
                    check_execution_allowed=check_execution_allowed,
                )
                allow_flag["ok"] = False  # stop right after leg 1 completes
                return res

        bridge_split = _SplitStopBridge(auto_fill=True)
        bridge_split.connect()
        bridge_split.seed_position("SHFE.rb2701", "LONG", today_qty=1, yesterday_qty=1, avg_price="3500")
        st_split = default_symbol_state()
        st_split["position"] = dict(st_sl["position"])
        out_sp, _res_sp = run_once(
            state=st_split,
            snapshot=_make_quote("SHFE.rb2701", 3480.0, day_high=3510.0, day_low=3480.0),
            account=bridge_split.get_account(),
            frame={"wall_time": "2026-12-18T10:00:00+08:00"},
            spec=spec,
            settings={"block_trading_breaks": False},
            bridge=bridge_split,
            session_window=session,
            contract_id="SHFE.rb2701",
            check_execution_allowed=lambda: (allow_flag["ok"], "STRATEGY_STOPPED"),
        )
        # Only leg 1 (CLOSE_TODAY 1) ran; leg 2 (CLOSE 1) was stopped cleanly!
        self.assertEqual(len(bridge_split.submitted_intents), 1)
        self.assertEqual(bridge_split.submitted_intents[0].offset, "CLOSE_TODAY")
        self.assertEqual(out_sp["decision"]["reason"], "STOP_LOSS")

    def test_rr09_post_send_save_failure_warns_blocks_unsafe_send_and_ctp_stderr_is_captured_redacted(self) -> None:
        from strategy_core.market.ctp_market import SubprocessCtpMarketClient
        from strategy_core.market.market_data import CtpFeedConfig

        # (a) R06-d: Post-send store.save failure does NOT remap order to not-sent, preserves pending, blocks future sends until save recovers
        session = resolve_session_window("SHFE.rb2701", datetime(2026, 12, 18, 10, 0, 0, tzinfo=_BEIJING))
        spec = {
            "contract_id": "SHFE.rb2701",
            "tick_size": "1",
            "multiplier": "10",
            "open_offset": "20",
            "stop_offset": "10",
            "profit_offset": "30",
            "order_volume": 1,
        }
        bridge = MockBridge(auto_fill=False)
        bridge.connect()
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.json")
            st = default_symbol_state()
            all_states = {"SHFE.rb2701": st}
            save_attempts = {"n": 0, "fail_after_first": True}
            orig_save = store.save

            def _flaky_save(data):
                save_attempts["n"] += 1
                if save_attempts["fail_after_first"] and save_attempts["n"] >= 2:
                    raise OSError("simulated post-send disk error")
                return orig_save(data)

            with patch.object(store, "save", side_effect=_flaky_save):
                out1, res1 = run_once(
                    state=st,
                    snapshot=_make_quote("SHFE.rb2701", 3520.0, day_high=3520.0, day_low=3500.0),
                    account=bridge.get_account(),
                    frame={"wall_time": "2026-12-18T10:00:00+08:00"},
                    spec=spec,
                    settings={"block_trading_breaks": False, "first_minute_hysteresis_enabled": False},
                    bridge=bridge,
                    session_window=session,
                    contract_id="SHFE.rb2701",
                    store=store,
                    all_states=all_states,
                )
            self.assertIsNotNone(res1)
            self.assertTrue(res1.ok)
            self.assertIsNotNone(st["pending_order"])
            self.assertIn("persist_error", st)
            self.assertTrue(any(w.startswith("STATE_PERSIST_FAILED:") for w in out1["warnings"]))

            # While disk save still fails, a subsequent send attempt is blocked with visible warning
            st_flat = default_symbol_state()
            st_flat["persist_error"] = "simulated disk error"
            with patch.object(store, "save", side_effect=OSError("still failing")):
                out2, res2 = run_once(
                    state=st_flat,
                    snapshot=_make_quote("SHFE.rb2701", 3520.0, day_high=3520.0, day_low=3500.0),
                    account=bridge.get_account(),
                    frame={"wall_time": "2026-12-18T10:01:00+08:00"},
                    spec=spec,
                    settings={"block_trading_breaks": False, "first_minute_hysteresis_enabled": False},
                    bridge=bridge,
                    session_window=session,
                    contract_id="SHFE.rb2701",
                    store=store,
                    all_states={"SHFE.rb2701": st_flat},
                )
            self.assertIsNone(res2)
            self.assertTrue(out2["decision"]["reason"].startswith("EXECUTION_STOPPED:STATE_PERSIST_DIRTY"))
            self.assertTrue(any(w.startswith("STATE_PERSIST_FAILED:") for w in out2["decision"]["warnings"]))

            # Once store.save recovers, persist_error clears cleanly
            run_once(
                state=st_flat,
                snapshot=_make_quote("SHFE.rb2701", 3505.0, day_high=3510.0, day_low=3500.0),
                account=bridge.get_account(),
                frame={"wall_time": "2026-12-18T10:02:00+08:00"},
                spec=spec,
                settings={"block_trading_breaks": False, "first_minute_hysteresis_enabled": False},
                bridge=bridge,
                session_window=session,
                contract_id="SHFE.rb2701",
                store=store,
                all_states={"SHFE.rb2701": st_flat},
            )
            self.assertNotIn("persist_error", st_flat)

        # (b) R06-e: CTP worker subprocess stderr is captured non-blockingly and redacted
        script = "import sys; sys.stderr.write('worker crash password=supersecret99 detail=ok\\n'); sys.stderr.flush(); sys.exit(7)"
        client = SubprocessCtpMarketClient(
            CtpFeedConfig(enabled=True, front_url="tcp://127.0.0.1:1"),
            boot_id="test-rr09",
            worker_command_override=[sys.executable, "-c", script],
        )
        try:
            client.start(["SHFE.rb2701"])
            deadline = time.monotonic() + 3.0
            st_feed = client.status()
            while time.monotonic() < deadline and not st_feed.get("last_stderr_tail"):
                time.sleep(0.05)
                st_feed = client.status()
            tail = st_feed.get("last_stderr_tail") or []
            self.assertTrue(tail, f"Expected non-empty stderr tail, got status={st_feed}")
            joined = "\n".join(tail)
            self.assertIn("worker crash", joined)
            self.assertNotIn("supersecret99", joined)
            self.assertIn("password=<REDACTED>", joined)
        finally:
            client.close()


if __name__ == "__main__":
    unittest.main()
