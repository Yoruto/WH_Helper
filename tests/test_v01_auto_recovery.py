"""Regression suite for WH_Helper V0.1 Automatic Runtime Recovery (V01-AUTO-RECOVERY).

Covers D01-D14 and deterministic matrix scenarios T01-T25:
- Read-only timeout classification (never creates trading UNKNOWN / global pause)
- Watchdog & RecoveryManager never short-circuit on generic paused flags
- Bounded backoff retry exhaustion (no permanent manual pause on recoverable disconnect)
- Process rebound decoupled from transient unreadable account snapshot
- Decoupled engine start gate (allows DISCONNECTED/NOT_LOGGED_IN/PARTIAL; blocks ACCOUNT_MISMATCH)
- Core automatic reconciliation for active, partial-fill+cancel, terminal, not-sent, and SHFE.ru2705 UNKNOWN
- Localized worst-case occupancy (single-contract UNKNOWN does not globally freeze unrelated contracts)
- Core <-> Bridge automatic recovery synchronization (auto-clears reconcile flags without manual click)
- Simplified 4-state user-facing Workbench alert banner (NORMAL / RECOVERING / DEGRADED / MANUAL_REQUIRED)
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sys
import unittest

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from bridges.wh6.bridge import WH6Bridge
from bridges.wh6.guard import WH6ProcessInfo, WH6SafetyError
from bridges.wh6.recovery import RecoveryConfig, WH6RecoveryManager, compute_backoff_seconds
from bridges.wh6.watchdog import WH6Watchdog
from contracts import (
    AccountConnectionReport,
    AccountConnectionState,
    AccountSnapshot,
    BridgeError,
    BridgeStatus,
    Order,
    OrderStatus,
    Position,
)
from strategy_core.runtime.runner import MultiSymbolRunner
from strategy_core.state import default_symbol_state, reconcile_symbol_state
from workbench.services.account_service import evaluate_start_gate
from workbench.services.models import StartGateAction
from workbench.view_state import derive_alert_banner

_BJ = timezone(timedelta(hours=8))


def _fake_proc(pid: int = 4242, account: str = "188****0001") -> WH6ProcessInfo:
    return WH6ProcessInfo(
        pid=pid,
        exe_path=r"C:\wh6\wh6.exe",
        main_hwnd=1001,
        caption=f"WH6 模拟 {account} 权益:100000 可用:90000 风险度:10%",
        wh6_version="6.8.964",
        masked_account=account,
    )


class V01AutoRecoveryTests(unittest.TestCase):
    def test_d05_read_only_timeout_never_creates_unknown_or_pauses_bridge(self) -> None:
        bridge = WH6Bridge(pid=4242, auto_start_watchdog=False)
        bridge._bind_process(_fake_proc(4242))

        bridge._watchdog.mark_operation_start("get_account", category="READ")
        res = bridge._handle_operation_timeout("get_account", 30.0)
        bridge._watchdog.mark_operation_end()

        self.assertEqual(res, "READ_TIMEOUT_DEGRADED")
        st = bridge._recovery.state
        self.assertTrue(st.read_degraded)
        self.assertTrue(st.auto_recovering)
        self.assertFalse(st.paused)
        self.assertFalse(st.requires_manual)
        self.assertFalse(st.reconcile_required)
        self.assertFalse(st.in_flight_uncertain)

    def test_d05_read_timeout_does_not_clear_existing_trading_unknown(self) -> None:
        bridge = WH6Bridge(pid=4242, auto_start_watchdog=False)
        bridge._bind_process(_fake_proc(4242))
        bridge._mark_send_uncertain("prior send uncertain", action="SUBMIT_UNKNOWN_RECONCILING")

        bridge._watchdog.mark_operation_start("get_account", category="READ")
        bridge._handle_operation_timeout("get_account", 28.0)
        bridge._watchdog.mark_operation_end()

        st = bridge._recovery.state
        self.assertTrue(st.in_flight_uncertain)
        self.assertTrue(st.reconcile_required)
        self.assertFalse(st.paused)

    def test_d01_d02_d03_backoff_and_continuous_recovery_after_retry_budget_exhausted(self) -> None:
        # Backoff ladder: 2 -> 5 -> 10 -> 30 -> 30
        self.assertEqual(compute_backoff_seconds(0, 5.0), 2.0)
        self.assertEqual(compute_backoff_seconds(1, 5.0), 5.0)
        self.assertEqual(compute_backoff_seconds(2, 5.0), 10.0)
        self.assertEqual(compute_backoff_seconds(3, 5.0), 30.0)
        self.assertEqual(compute_backoff_seconds(9, 5.0), 30.0)

        launch_calls = {"n": 0}
        network_up = {"ok": False}

        def fake_verify(_pid):
            if not network_up["ok"]:
                raise WH6SafetyError("WH6 进程未运行")
            return _fake_proc(5002)

        def fake_launch(**_kwargs):
            launch_calls["n"] += 1
            if not network_up["ok"]:
                raise BridgeError("网络暂时断开", code="E_WH6_LAUNCH_TIMEOUT")
            return _fake_proc(5002)

        cfg = RecoveryConfig(enabled=True, max_retries=2, retry_cooldown_seconds=0.0, non_trading_silent=False)
        mgr = WH6RecoveryManager(
            config=cfg,
            verify_fn=fake_verify,
            launch_fn=fake_launch,
            collect_dialogs_fn=lambda _pid: [],
            now_fn=lambda: datetime(2026, 12, 18, 10, 0, tzinfo=_BJ),
        )
        wd = WH6Watchdog(
            recovery=mgr,
            run_serialized=lambda fn, *a, **kw: fn(*a),
            config=cfg,
            verify_fn=fake_verify,
            collect_dialogs_fn=lambda _pid: [],
        )

        # First two launch failures stay in bounded auto-recovery backoff;
        # the 3rd consecutive failure latches lifetime launch exhaustion (max_launch_failures=3).
        for _ in range(2):
            outcome = wd.probe_once()
            self.assertEqual(outcome, "RETRY_SCHEDULED")
            self.assertFalse(mgr.state.paused)
            self.assertFalse(mgr.state.requires_manual)
            self.assertTrue(mgr.state.auto_recovering)

        self.assertEqual(wd.probe_once(), "LAUNCH_EXHAUSTED")
        self.assertTrue(mgr.state.launch_exhausted)
        self.assertTrue(mgr.state.paused)
        self.assertTrue(mgr.state.requires_manual)
        self.assertFalse(mgr.state.auto_recovering)
        self.assertEqual(launch_calls["n"], 3)

        # Further probes while process stays missing do NOT relaunch again in this workbench lifetime.
        self.assertEqual(wd.probe_once(), "LAUNCH_EXHAUSTED")
        self.assertEqual(launch_calls["n"], 3)

        # If operator opens WH6 manually later, read-only health monitoring resumes cleanly.
        network_up["ok"] = True
        mgr._verify = lambda _pid: _fake_proc(5002)
        wd._verify = lambda _pid: _fake_proc(5002)
        self.assertEqual(wd.probe_once(), "HEALTHY")
        self.assertTrue(mgr.state.healthy)
        self.assertFalse(mgr.state.auto_recovering)

    def test_d04_rebound_with_unreadable_snapshot_awaits_snapshot_instead_of_pausing(self) -> None:
        readable = {"ok": False}
        cfg = RecoveryConfig(enabled=True, retry_cooldown_seconds=0.0, non_trading_silent=False)
        mgr = WH6RecoveryManager(
            config=cfg,
            verify_fn=lambda _pid: _fake_proc(6001),
            collect_dialogs_fn=lambda _pid: [],
            verify_account_fn=lambda _pid: readable["ok"],
            now_fn=lambda: datetime(2026, 12, 18, 10, 0, tzinfo=_BJ),
        )

        res1 = mgr._complete_rebound_recovery(_fake_proc(6001), action="RECONNECTED")
        self.assertEqual(res1, "RECOVERED_SNAPSHOT_PENDING")
        self.assertFalse(mgr.state.paused)
        self.assertTrue(mgr.state.snapshot_pending)
        self.assertTrue(mgr.state.auto_recovering)

        # Next recover_step once snapshot becomes readable clears snapshot_pending automatically
        readable["ok"] = True
        res2 = mgr.recover_step()
        self.assertEqual(res2, "HEALTHY")
        self.assertFalse(mgr.state.snapshot_pending)
        self.assertFalse(mgr.state.auto_recovering)

    def test_d09_start_gate_allows_partial_and_disconnected_but_blocks_account_mismatch(self) -> None:
        for state in (
            AccountConnectionState.DISCONNECTED,
            AccountConnectionState.NOT_LOGGED_IN,
            AccountConnectionState.PARTIAL,
            AccountConnectionState.CONNECTED,
        ):
            rep = AccountConnectionReport(
                state=state,
                account_connected=(state in {AccountConnectionState.PARTIAL, AccountConnectionState.CONNECTED}),
                trading_ready=(state == AccountConnectionState.CONNECTED),
                message=f"state={state.value}",
            )
            dec = evaluate_start_gate(rep)
            self.assertEqual(dec.action, StartGateAction.ALLOW, msg=f"Should allow start in {state}")

        mismatch = AccountConnectionReport(
            state=AccountConnectionState.ACCOUNT_MISMATCH,
            account_connected=False,
            trading_ready=False,
            message="账号不匹配",
        )
        self.assertEqual(evaluate_start_gate(mismatch).action, StartGateAction.BLOCK)

        auth_unhealthy = AccountConnectionReport(
            state=AccountConnectionState.UNHEALTHY,
            account_connected=False,
            trading_ready=False,
            message="需要验证码",
            details={"auth_blocked": True},
        )
        self.assertEqual(evaluate_start_gate(auth_unhealthy).action, StartGateAction.BLOCK)

    def test_ru2705_auto_reconcile_active_partial_terminal_and_not_sent(self) -> None:
        # 1) Late active order binds & exits UNKNOWN immediately
        st = default_symbol_state()
        st["trading_day"] = "2026-12-18"
        st["pending_order"] = {
            "client_order_id": "cid-ru-1",
            "effect": "OPEN",
            "direction": "LONG",
            "quantity": 2,
            "original_qty": 2,
            "status": "UNKNOWN",
            "send_state": "SEND_POSSIBLE",
            "trading_day": "2026-12-18",
            "baseline_order_ids": ["OLD-1"],
            "target": {"direction": "LONG", "theory": "15000", "stop": "50", "profit": "100"},
        }
        snap_active = AccountSnapshot(
            captured_at="2026-12-18T10:00:00+08:00",
            positions=[],
            orders=[
                Order(
                    order_id="NEW-RU-1",
                    contract="SHFE.ru2705",
                    side="BUY",
                    offset="OPEN",
                    quantity=2,
                    filled_quantity=1,
                    status=OrderStatus.PARTIAL,
                )
            ],
        )
        warns = reconcile_symbol_state(st, "SHFE.ru2705", snap_active, trading_day="2026-12-18")
        self.assertTrue(any(w.startswith("PENDING_BOUND:NEW-RU-1:PARTIAL") for w in warns))
        self.assertEqual(st["pending_order"]["order_id"], "NEW-RU-1")
        self.assertEqual(st["pending_order"]["send_state"], "NATIVE_SEEN")
        self.assertEqual(len(st["fills"]), 1)
        self.assertEqual(st["fills"][0]["quantity"], 1)

        # 2) Subsequent cancel with same filled=1 does NOT double-apply fill
        snap_canceled = AccountSnapshot(
            captured_at="2026-12-18T10:01:00+08:00",
            positions=[Position(contract="SHFE.ru2705", direction="LONG", today_qty=1, yesterday_qty=0, total_qty=1)],
            orders=[
                Order(
                    order_id="NEW-RU-1",
                    contract="SHFE.ru2705",
                    side="BUY",
                    offset="OPEN",
                    quantity=2,
                    filled_quantity=1,
                    status=OrderStatus.CANCELED,
                )
            ],
        )
        warns2 = reconcile_symbol_state(st, "SHFE.ru2705", snap_canceled, trading_day="2026-12-18")
        self.assertTrue(any(w.startswith("PENDING_TERMINAL:NEW-RU-1:CANCELED") for w in warns2))
        self.assertIsNone(st["pending_order"])
        self.assertEqual(len(st["fills"]), 1)  # strictly idempotent!

        # 3) Empty order list does NOT clear UNKNOWN without evidence
        st_unk = default_symbol_state()
        st_unk["pending_order"] = {
            "client_order_id": "cid-ru-2",
            "effect": "OPEN",
            "direction": "LONG",
            "quantity": 1,
            "status": "UNKNOWN",
            "send_state": "SEND_POSSIBLE",
            "trading_day": "2026-12-18",
            "baseline_order_ids": [],
        }
        reconcile_symbol_state(
            st_unk,
            "SHFE.ru2705",
            AccountSnapshot(captured_at="2026-12-18T10:02:00+08:00", positions=[], orders=[]),
            trading_day="2026-12-18",
        )
        self.assertIsNotNone(st_unk["pending_order"])

        # 4) Explicit definitely_not_sent clears pending automatically
        st_unk["pending_order"]["definitely_not_sent"] = True
        warns4 = reconcile_symbol_state(
            st_unk,
            "SHFE.ru2705",
            AccountSnapshot(captured_at="2026-12-18T10:03:00+08:00", positions=[], orders=[]),
            trading_day="2026-12-18",
        )
        self.assertIsNone(st_unk["pending_order"])
        self.assertTrue(any(w.startswith("PENDING_CLEARED_NOT_SENT:") for w in warns4))

    def test_d07_d08_single_contract_unknown_computes_occupancy_and_core_clears_bridge(self) -> None:
        bridge = WH6Bridge(pid=4242, auto_start_watchdog=False)
        bridge._bind_process(_fake_proc(4242))
        bridge._mark_send_uncertain("ru2705 uncertain", action="SUBMIT_UNKNOWN_RECONCILING")
        self.assertTrue(bridge._recovery.state.reconcile_required)
        self.assertFalse(bridge._recovery.state.paused)

        # Worst-case occupancy calculation does not return indeterminate when margin_per_lot or multiplier+price exists
        states = {
            "SHFE.ru2705": {
                "pending_order": {
                    "effect": "OPEN",
                    "direction": "LONG",
                    "original_qty": 2,
                    "filled_qty": 0,
                    "status": "UNKNOWN",
                    "send_state": "SEND_POSSIBLE",
                    "limit_price": "15000",
                }
            },
            "DCE.y2705": {"pending_order": None, "position": None},
        }
        specs = {
            "SHFE.ru2705": {"contract_id": "SHFE.ru2705", "multiplier": "10", "margin_per_lot": "20000"},
            "DCE.y2705": {"contract_id": "DCE.y2705", "multiplier": "10", "margin_per_lot": "8000"},
        }
        extra_margin, extra_syms, indet = MultiSymbolRunner._compute_unconfirmed_open_occupancy(
            states, AccountSnapshot(captured_at="2026-12-18T10:00:00+08:00", positions=[], orders=[]), specs
        )
        self.assertEqual(extra_margin, Decimal("40000"))
        self.assertEqual(extra_syms, 1)
        self.assertFalse(indet)

        # Core automatic notification clears Bridge flags without manual click
        bridge.notify_core_reconciled(resolved_contracts=["SHFE.ru2705"], has_remaining_unknown=False)
        self.assertFalse(bridge._recovery.state.reconcile_required)
        self.assertFalse(bridge._recovery.state.in_flight_uncertain)
        self.assertFalse(bridge._recovery.state.paused)

    def test_fix06_four_state_alert_banner_projection(self) -> None:
        # 1) NORMAL
        b_ok = derive_alert_banner(
            status=BridgeStatus(bridge_name="wh6", connected=True, ready=True, details={"watchdog": {}}),
            engine_running=True,
        )
        self.assertFalse(b_ok.visible)
        self.assertEqual(b_ok.runtime_state, "NORMAL")

        # 2) RECOVERING (read_degraded / auto_recovering)
        b_rec = derive_alert_banner(
            status=BridgeStatus(
                bridge_name="wh6",
                connected=True,
                ready=True,
                details={"watchdog": {"auto_recovering": True, "read_degraded": True, "last_error": "只读超时重试中"}},
            ),
            engine_running=True,
        )
        self.assertTrue(b_rec.visible)
        self.assertEqual(b_rec.runtime_state, "RECOVERING")
        self.assertFalse(b_rec.can_resume_pause)
        self.assertFalse(b_rec.can_reconcile_now)

        # 3) DEGRADED (localized UNKNOWN pending order)
        b_deg = derive_alert_banner(
            status=BridgeStatus(bridge_name="wh6", connected=True, ready=True, details={"watchdog": {}}),
            saved_states={"SHFE.ru2705": {"pending_order": {"status": "UNKNOWN", "send_state": "SEND_POSSIBLE"}}},
            engine_running=True,
        )
        self.assertTrue(b_deg.visible)
        self.assertEqual(b_deg.runtime_state, "DEGRADED")
        self.assertEqual(b_deg.level, "warn")
        self.assertFalse(b_deg.can_reconcile_now)
        self.assertFalse(b_deg.can_clear_unknown_orders)

        # 4) MANUAL_REQUIRED (auth_blocked)
        b_man = derive_alert_banner(
            status=BridgeStatus(
                bridge_name="wh6",
                connected=True,
                ready=False,
                details={
                    "watchdog": {
                        "auth_blocked": True,
                        "paused": True,
                        "requires_manual": True,
                        "paused_reason": "需要验证码",
                    }
                },
            ),
            engine_running=True,
        )
        self.assertTrue(b_man.visible)
        self.assertEqual(b_man.runtime_state, "MANUAL_REQUIRED")
        self.assertEqual(b_man.level, "error")
        self.assertTrue(b_man.can_resume_pause)

    def test_wh6_bridge_derives_margin_and_frozen_for_auto_sizing(self) -> None:
        from unittest.mock import patch
        from bridges.wh6.reader import AccountSnapshot as RawSnap

        bridge = WH6Bridge(pid=4242, auto_start_watchdog=False)
        bridge._bind_process(_fake_proc(4242))

        raw_with_pos = RawSnap(
            captured_at="2026-12-18T23:15:00+08:00",
            process=_fake_proc(4242),
            funds={"equity": Decimal("919142"), "available": Decimal("899142"), "risk_ratio": Decimal("0.0218")},
            account_hwnd=1234,
            account_window_minimized=False,
            current_contract="ag2702",
            positions=[{"合约": "ag2702", "方向": "多", "总仓": "1", "今仓": "1", "昨仓": "0", "保证金": "15000"}],
            orders=[],
            trades=[],
            positions_complete=True,
            orders_complete=True,
            trades_complete=True,
        )
        with patch.object(bridge, "_read_raw_account", return_value=raw_with_pos):
            snap = bridge.get_account()
        self.assertEqual(snap.margin, Decimal("15000"))
        self.assertEqual(snap.frozen_margin, Decimal("5000"))

        # Unreadable equity/available must keep margin/frozen_margin as None (never fabricate 0)
        raw_unreadable = RawSnap(
            captured_at="2026-12-18T23:15:01+08:00",
            process=_fake_proc(4242),
            funds={"equity": None, "available": None, "risk_ratio": None},
            account_hwnd=1234,
            account_window_minimized=False,
            current_contract="ag2702",
            positions=[],
            orders=[],
            trades=[],
        )
        with patch.object(bridge, "_read_raw_account", return_value=raw_unreadable):
            snap_bad = bridge.get_account()
        self.assertIsNone(snap_bad.margin)
        self.assertIsNone(snap_bad.frozen_margin)

    def test_b01_connect_and_launch_recoverable_failure_still_starts_watchdog(self) -> None:
        from unittest.mock import patch

        bridge = WH6Bridge(pid=4242, auto_start_watchdog=True)
        with (
            patch("bridges.wh6.bridge.verify_simulation_process", side_effect=WH6SafetyError("WH6 进程未运行")),
            patch.object(bridge._watchdog, "start") as start_wd,
        ):
            with self.assertRaises(BridgeError) as ctx:
                bridge.connect()
            self.assertEqual(ctx.exception.code, "E_WH6_SAFETY")
            start_wd.assert_called_once()
            self.assertFalse(bridge._recovery.state.healthy)
            self.assertTrue(bridge._recovery.state.auto_recovering)

        # Manual account mismatch must NOT start watchdog loop, and marks auth_blocked
        bridge2 = WH6Bridge(pid=4242, auto_start_watchdog=True)
        with (
            patch(
                "bridges.wh6.bridge.verify_simulation_process",
                side_effect=WH6SafetyError("账号不匹配", code="E_WH6_ACCOUNT_MISMATCH"),
            ),
            patch.object(bridge2._watchdog, "start") as start_wd2,
        ):
            with self.assertRaises(BridgeError) as ctx2:
                bridge2.connect()
            self.assertEqual(ctx2.exception.code, "E_WH6_ACCOUNT_MISMATCH")
            start_wd2.assert_not_called()
            self.assertTrue(bridge2._recovery.state.auth_blocked)

        # launch_and_login recoverable failure starts watchdog; manual auth failure pauses with auth_blocked
        bridge3 = WH6Bridge(pid=4242, auto_start_watchdog=True)
        with (
            patch(
                "bridges.wh6.bridge.launch_and_login_wh6",
                side_effect=BridgeError("登录超时", code="E_WH6_LAUNCH_TIMEOUT"),
            ),
            patch.object(bridge3._watchdog, "start") as start_wd3,
        ):
            with self.assertRaises(BridgeError):
                bridge3.launch_and_login()
            start_wd3.assert_called_once()
            self.assertFalse(bridge3._recovery.state.healthy)

        bridge4 = WH6Bridge(pid=4242, auto_start_watchdog=True)
        with (
            patch(
                "bridges.wh6.bridge.launch_and_login_wh6",
                side_effect=BridgeError("密码错误", code="E_INVALID_CREDENTIALS"),
            ),
            patch.object(bridge4._watchdog, "start") as start_wd4,
        ):
            with self.assertRaises(BridgeError):
                bridge4.launch_and_login()
            start_wd4.assert_not_called()
            self.assertTrue(bridge4._recovery.state.auth_blocked)

    def test_b02_disconnect_and_unreadable_snapshot_never_report_healthy(self) -> None:
        from bridges.wh6.ui_tree import DialogObservation

        readable = {"ok": False}
        dialogs: list[DialogObservation] = [
            DialogObservation(
                hwnd=901,
                title="连接提示",
                class_name="#32770",
                body_texts=("网络断开",),
                buttons={"确定": 1},
            )
        ]
        cfg = RecoveryConfig(enabled=True, retry_cooldown_seconds=0.0, non_trading_silent=False)
        mgr = WH6RecoveryManager(
            config=cfg,
            verify_fn=lambda _pid: _fake_proc(6002),
            launch_fn=lambda **_kw: _fake_proc(6002),
            collect_dialogs_fn=lambda _pid: list(dialogs),
            dismiss_fn=lambda _dlg, _btn: dialogs.clear() is None or True,
            verify_account_fn=lambda _pid: readable["ok"],
            now_fn=lambda: datetime(2026, 12, 18, 10, 0, tzinfo=_BJ),
        )

        # Disconnect popup dismissed + rebound, but account unreadable -> healthy MUST stay False
        res1 = mgr.recover_step()
        self.assertEqual(res1, "RECOVERED_SNAPSHOT_PENDING")
        self.assertFalse(mgr.state.healthy)
        self.assertTrue(mgr.state.snapshot_pending)

        # Even if popup vanished and snapshot_pending were cleared, unhealthy state must verify account first
        mgr.state.snapshot_pending = False
        res2 = mgr.recover_step()
        self.assertEqual(res2, "RECOVERED_SNAPSHOT_PENDING")
        self.assertFalse(mgr.state.healthy)

        # Once account is readable -> transitions to HEALTHY
        readable["ok"] = True
        res3 = mgr.recover_step()
        self.assertEqual(res3, "HEALTHY")
        self.assertTrue(mgr.state.healthy)
        self.assertFalse(mgr.state.snapshot_pending)

    def test_b03_cancel_unknown_retries_only_when_alive_order_confirmed_in_fresh_snapshot(self) -> None:
        import time
        from contracts import ExecutionResult
        from strategy_core.execution.types import BrokerOrderState, CancelStatus, SendState
        from strategy_core.runtime.runner import run_once

        class _CancelTrackingBridge:
            def __init__(self) -> None:
                self.canceled: list[str] = []

            def cancel_order(
                self,
                order_id: str,
                *,
                before_cancel_boundary=None,
                check_execution_allowed=None,
            ) -> ExecutionResult:
                del check_execution_allowed
                if before_cancel_boundary is not None:
                    before_cancel_boundary()
                self.canceled.append(order_id)
                return ExecutionResult(
                    ok=True,
                    status=OrderStatus.CANCELED,
                    order_id=order_id,
                    reason="CANCELED",
                )

        def _base_state(cancel_status: str) -> dict:
            st = default_symbol_state()
            st["trading_day"] = "2026-12-18"
            st["pending_order"] = {
                "client_order_id": "cid-b03",
                "order_id": "ORD-B03",
                "native_id": "ORD-B03",
                "effect": "OPEN",
                "direction": "LONG",
                "quantity": 1,
                "original_qty": 1,
                "filled_qty": 0,
                "status": "SUBMITTED",
                "send_state": SendState.NATIVE_SEEN.value,
                "broker_state": BrokerOrderState.ALIVE.value,
                "cancel_status": cancel_status,
                "cancel_attempts": 1,
                "last_cancel_at": time.time() - 30.0,
                "submitted_at": time.time() - 120.0,
                "trading_day": "2026-12-18",
            }
            return st

        from strategy_core.scheduling import SessionWindow

        spec = {"contract_id": "SHFE.ru2705", "tick_size": "5", "multiplier": "10", "enabled": True}
        frame = {
            "time": "2026-12-18T02:00:00Z",
            "wall_time": "2026-12-18T02:00:00Z",
            "last": "15000",
            "open": "15000",
            "high": "15005",
            "low": "14995",
        }
        window = SessionWindow(
            trading_day="2026-12-18",
            session_open="2026-12-18T01:00:00Z",
            session_close="2026-12-18T03:30:00Z",
            is_opening_session=True,
            force_close_at_end=False,
        )
        settings = {"pending_cancel_seconds": 10.0}

        # 1) orders unreadable (None) -> sync_missing=True -> must NOT retry cancel
        st1 = _base_state(CancelStatus.UNKNOWN.value)
        br1 = _CancelTrackingBridge()
        snap_unreadable = AccountSnapshot(captured_at="2026-12-18T10:00:00+08:00", positions=[], orders=None)
        run_once(
            state=st1,
            snapshot=None,
            account=snap_unreadable,
            frame=frame,
            spec=spec,
            settings=settings,
            bridge=br1,
            session_window=window,
        )
        self.assertEqual(br1.canceled, [])

        # 2) orders readable, order missing -> sync_missing=True -> must NOT retry cancel
        st2 = _base_state(CancelStatus.UNKNOWN.value)
        br2 = _CancelTrackingBridge()
        snap_empty = AccountSnapshot(captured_at="2026-12-18T10:00:00+08:00", positions=[], orders=[])
        run_once(
            state=st2,
            snapshot=None,
            account=snap_empty,
            frame=frame,
            spec=spec,
            settings=settings,
            bridge=br2,
            session_window=window,
        )
        self.assertEqual(br2.canceled, [])

        # 3) cancel_status == SEND_POSSIBLE -> even if ALIVE, must NOT retry cancel
        alive_order = Order(
            order_id="ORD-B03",
            contract="SHFE.ru2705",
            side="BUY",
            offset="OPEN",
            quantity=1,
            filled_quantity=0,
            status=OrderStatus.SUBMITTED,
        )
        snap_alive = AccountSnapshot(captured_at="2026-12-18T10:00:00+08:00", positions=[], orders=[alive_order])
        st3 = _base_state(CancelStatus.SEND_POSSIBLE.value)
        br3 = _CancelTrackingBridge()
        run_once(
            state=st3,
            snapshot=None,
            account=snap_alive,
            frame=frame,
            spec=spec,
            settings=settings,
            bridge=br3,
            session_window=window,
        )
        self.assertEqual(br3.canceled, [])

        # 4) cancel_status == UNKNOWN + fresh snapshot confirms same order ALIVE -> MUST retry cancel
        st4 = _base_state(CancelStatus.UNKNOWN.value)
        br4 = _CancelTrackingBridge()
        run_once(
            state=st4,
            snapshot=None,
            account=snap_alive,
            frame=frame,
            spec=spec,
            settings=settings,
            bridge=br4,
            session_window=window,
        )
        self.assertEqual(br4.canceled, ["ORD-B03"])


if __name__ == "__main__":
    unittest.main()
