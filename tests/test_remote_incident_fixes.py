"""Regression tests for remote test-machine incident fixes (2026-12-25).

Covers:
1. WH6 '免责声明及隐私政策' SAFE_DISMISS classification & checkbox-gated dismissal (never clicking '拒绝').
2. Watchdog/RecoveryManager post-launch backoff timestamp (fixes stale pre-launch now_mono bug).
3. Explicit manual AccountService.launch_terminal() resetting automatic E_WH6_LAUNCH_EXHAUSTED latch.
4. Launcher login resubmission when dialog stays open/reopens and timeout dialog diagnostics.
5. Strategy Core PRE_SEND_COOLDOWN bounded backoff (5s->10s->20s->30s) without mutating consecutive_rejects/day_stop.
6. ViewState alert banner surfacing UNKNOWN_POPUP_OBSERVED above UNTRACKED_POS warnings with readable title.
7. Workbench _on_tick_events rejection log throttling.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bridges.mock import MockBridge
from bridges.wh6.bridge import WH6Bridge
from bridges.wh6.guard import WH6ProcessInfo, WH6SafetyError
from bridges.wh6.launcher import _handle_prompt_dialogs, launch_and_login_wh6
from bridges.wh6.recovery import RecoveryConfig, WH6RecoveryManager
from bridges.wh6.ui_tree import DialogObservation, PopupCategory, PopupGuard, load_ui_map
from bridges.wh6.ui_tree.win32_adapter import dismiss_dialog
from contracts import (
    AccountSnapshot,
    BridgeError,
    BridgeStatus,
    ExecutionResult,
    OrderStatus,
)
from strategy_core.market.market_data import MarketQuoteSnapshot
from strategy_core.runtime import default_symbol_spec, default_trade_settings, run_once
from strategy_core.state import StateStore, default_symbol_state
from workbench.reasons import format_recovery_detail, format_reason_text
from workbench.services.account_service import AccountService
from workbench.view_state import derive_alert_banner

_BJ = timezone(timedelta(hours=8))
_CID = "SHFE.ao2702"


def _fake_proc(pid: int = 17224) -> WH6ProcessInfo:
    return WH6ProcessInfo(
        pid=pid,
        exe_path=r"D:\wh6模拟版\mytrader_wh.exe",
        main_hwnd=1000,
        wh6_version="6.8.964",
        masked_account="131*****959",
        caption="wh6 － Ver6.8.964 文华模拟 - 131*****959",
    )


class DisclaimerPopupTests(unittest.TestCase):
    def test_disclaimer_classified_safe_dismiss_ok_button_never_reject(self) -> None:
        ui_map = load_ui_map()
        dismissed: list[tuple[int, str | None]] = []
        guard = PopupGuard(
            ui_map,
            dismiss_fn=lambda dlg, btn: dismissed.append((dlg.hwnd, btn)) is None or True,
        )
        dlg = DialogObservation(
            hwnd=5001,
            title="免责声明及隐私政策",
            class_name="#32770",
            body_texts=("我已知晓并同意，不再提示", "确定", "拒绝"),
            buttons={"我已知晓并同意，不再提示": 51, "确定": 52, "拒绝": 53},
        )
        decs = guard.sweep([dlg])
        self.assertEqual(len(decs), 1)
        self.assertEqual(decs[0].category, PopupCategory.SAFE_DISMISS)
        self.assertEqual(decs[0].rule_name, "safe_disclaimer_privacy")
        self.assertEqual(decs[0].dismiss_button, "确定")
        self.assertEqual(dismissed, [(5001, "确定")])
        self.assertIsNone(guard.has_blocking_alert(decs))

    def test_dismiss_dialog_ticks_consent_checkbox_before_clicking_ok(self) -> None:
        state = {"checked": False, "closed": False, "clicks": []}

        def _is_win(h: int) -> bool:
            return not state["closed"] or h != 5001

        def _is_vis(h: int) -> bool:
            return not state["closed"]

        def _is_enabled(h: int) -> bool:
            if h == 52:
                return state["checked"]
            return True

        def _send_msg(h: int, msg: int, _w: int = 0, _l: int = 0, *, timeout_ms: int = 2000) -> tuple[bool, int]:
            del msg, _w, _l, timeout_ms
            return (True, 1 if (h == 51 and state["checked"]) else 0)

        def _post_msg(h: int, _msg: int, _w: int, _l: int) -> None:
            state["clicks"].append(h)
            if h == 51:
                state["checked"] = True
            elif h == 52 and state["checked"]:
                state["closed"] = True

        dlg = DialogObservation(
            hwnd=5001,
            title="免责声明及隐私政策",
            class_name="#32770",
            body_texts=(),
            buttons={"我已知晓并同意，不再提示": 51, "确定": 52, "拒绝": 53},
        )
        with (
            patch("bridges.wh6.ui_tree.win32_adapter.win32gui.IsWindow", side_effect=_is_win),
            patch("bridges.wh6.ui_tree.win32_adapter.win32gui.IsWindowVisible", side_effect=_is_vis),
            patch("bridges.wh6.ui_tree.win32_adapter.win32gui.IsWindowEnabled", side_effect=_is_enabled),
            patch("bridges.wh6.ui_tree.win32_adapter.send_message_timeout", side_effect=_send_msg),
            patch("bridges.wh6.ui_tree.win32_adapter.win32gui.PostMessage", side_effect=_post_msg),
        ):
            ok = dismiss_dialog(dlg, "确定")
        self.assertTrue(ok)
        self.assertEqual(state["clicks"], [51, 52])
        self.assertNotIn(53, state["clicks"])

    def test_launcher_handle_prompt_dialogs_dismisses_disclaimer(self) -> None:
        state = {"checked": False, "clicks": []}

        def _is_enabled(h: int) -> bool:
            return state["checked"] if h == 52 else True

        def _post_msg(h: int, _msg: int, _w: int, _l: int) -> None:
            state["clicks"].append(h)
            if h == 51:
                state["checked"] = True

        with (
            patch(
                "bridges.wh6.launcher._find_dialog_buttons",
                return_value={"我已知晓并同意，不再提示": 51, "确定": 52, "拒绝": 53},
            ),
            patch("bridges.wh6.launcher.win32gui.IsWindow", return_value=True),
            patch("bridges.wh6.launcher.win32gui.IsWindowEnabled", side_effect=_is_enabled),
            patch("bridges.wh6.launcher.send_message_timeout", return_value=(True, 0)),
            patch("bridges.wh6.launcher.win32gui.PostMessage", side_effect=_post_msg),
            patch("bridges.wh6.launcher.time.sleep"),
        ):
            _handle_prompt_dialogs([(5001, "#32770", "免责声明及隐私政策")])
        self.assertEqual(state["clicks"], [51, 52])
        self.assertNotIn(53, state["clicks"])


class RecoveryBackoffAndManualLaunchTests(unittest.TestCase):
    def test_slow_launch_failure_uses_post_failure_monotonic_for_backoff(self) -> None:
        clock = {"t": 1000.0}

        def _mono() -> float:
            return clock["t"]

        def _slow_fail_launch(**_kwargs):
            # Simulate a 45s login timeout
            clock["t"] += 45.0
            raise BridgeError("等待 WH6 模拟版登录超时 (45.0s)", code="E_WH6_LOGIN_TIMEOUT")

        mgr = WH6RecoveryManager(
            config=RecoveryConfig(
                enabled=True, max_launch_failures=3, retry_cooldown_seconds=5.0, non_trading_silent=False
            ),
            verify_fn=lambda _pid: (_ for _ in ()).throw(WH6SafetyError("未登录")),
            launch_fn=_slow_fail_launch,
            now_fn=lambda: datetime(2026, 12, 25, 8, 50, 1, tzinfo=_BJ),
        )

        with patch("bridges.wh6.recovery.time.monotonic", side_effect=_mono):
            res1 = mgr.recover_step()
            self.assertEqual(res1, "RETRY_SCHEDULED")
            # Backoff must be computed AFTER the 45s launch finished (1045.0 + 2.0 = 1047.0), not 1000.0 + 2.0!
            self.assertGreater(mgr.state.next_retry_at, 1045.0)
            self.assertEqual(mgr.state.next_retry_at, 1047.0)

            # 1 second later (1046.0) must still be in COOLDOWN instead of immediately firing attempt #2
            clock["t"] += 1.0
            res2 = mgr.recover_step()
            self.assertEqual(res2, "COOLDOWN")
            self.assertEqual(mgr.state.launch_failure_count, 1)

    def test_manual_account_service_launch_terminal_resets_exhaustion_latch(self) -> None:
        attempts = {"n": 0}

        def _launch(**_kwargs):
            attempts["n"] += 1
            if attempts["n"] <= 3:
                raise BridgeError(f"timeout #{attempts['n']}", code="E_WH6_LOGIN_TIMEOUT")
            return _fake_proc(17224)

        bridge = WH6Bridge(
            pid=17224,
            recovery_config=RecoveryConfig(enabled=True, max_launch_failures=3, retry_cooldown_seconds=0.0),
            auto_start_watchdog=False,
            auto_relaunch_enabled=True,
        )
        with patch("bridges.wh6.bridge.launch_and_login_wh6", side_effect=_launch):
            for _ in range(3):
                with self.assertRaises(BridgeError):
                    bridge.launch_and_login()
            self.assertTrue(bridge._recovery.state.launch_exhausted)

            # Automatic bridge.launch_and_login() remains latched
            with self.assertRaises(BridgeError) as ctx:
                bridge.launch_and_login()
            self.assertEqual(ctx.exception.code, "E_WH6_LAUNCH_EXHAUSTED")
            self.assertEqual(attempts["n"], 3)

            # Explicit operator click via AccountService.launch_terminal() resets latch and succeeds
            svc = AccountService(bridge)
            outcome = svc.launch_terminal()
            self.assertTrue(outcome.ok)
            self.assertEqual(attempts["n"], 4)
            self.assertFalse(bridge._recovery.state.launch_exhausted)
            self.assertEqual(bridge._recovery.state.launch_failure_count, 0)

    def test_launcher_resubmits_if_dialog_stays_open_and_reports_blocking_dialogs_on_timeout(self) -> None:
        clock = {"t": 0.0}
        clicks: list[int] = []

        def _mono() -> float:
            return clock["t"]

        def _sleep(dt: float) -> None:
            clock["t"] += dt

        with (
            patch("bridges.wh6.launcher.load_wh6_credentials") as mock_creds,
            patch("bridges.wh6.launcher.verify_simulation_process", side_effect=WH6SafetyError("未登录")),
            patch("bridges.wh6.launcher._find_wh6_pids", return_value=[17224]),
            patch(
                "bridges.wh6.launcher._enum_visible_windows",
                return_value=[
                    (100, "Afx:Main", "wh6 模拟"),
                    (200, "#32770", "登录窗口"),
                    (300, "#32770", "异常阻断弹窗"),
                ],
            ),
            patch(
                "bridges.wh6.launcher._find_trading_login_dialog",
                return_value=(200, {("Edit", 1001): 1, ("Edit", 1967): 2, ("Button", 1970): 3}),
            ),
            patch("bridges.wh6.launcher._fill_win32_edit"),
            patch("bridges.wh6.launcher.restore_and_focus"),
            patch("bridges.wh6.launcher.win32gui.PostMessage", side_effect=lambda h, *_a: clicks.append(h)),
            patch("bridges.wh6.launcher.time.monotonic", side_effect=_mono),
            patch("bridges.wh6.launcher.time.sleep", side_effect=_sleep),
        ):
            mock_creds.return_value.wh6_account = "13100000959"
            mock_creds.return_value.wh6_password = "dummy"
            with self.assertRaises(BridgeError) as ctx:
                launch_and_login_wh6(pid=17224, timeout=20.0)
        self.assertEqual(ctx.exception.code, "E_WH6_LOGIN_TIMEOUT")
        self.assertIn("异常阻断弹窗", str(ctx.exception))
        # Must have retried clicking login after >=12s instead of only clicking once and idling
        self.assertGreaterEqual(clicks.count(3), 2)


class PreSendCooldownTests(unittest.TestCase):
    def test_pre_send_recoverable_applies_short_backoff_without_day_stop_or_consecutive_rejects(self) -> None:
        class _PopupBlockedBridge(MockBridge):
            def submit_order(self, intent, *, before_send_boundary=None, check_execution_allowed=None):
                return ExecutionResult(
                    ok=False,
                    status=OrderStatus.REJECTED,
                    reason="RECOVERY_EXHAUSTED:S01_PREPARE:检测到未识别弹窗: 窗口类=#32770, 标题=陌生弹窗",
                    client_order_id=intent.client_order_id,
                    contract=intent.contract,
                    raw_details={
                        "error_code": "E_WH6_PRE_SEND",
                        "definitely_not_sent": True,
                        "send_possible": False,
                    },
                )

        spec = default_symbol_spec() | {
            "contract_id": _CID,
            "wh6_code": "ao2702",
            "tick_size": "1",
            "multiplier": "20",
            "open_offset": "19",
            "stop_offset": "6",
            "profit_offset": "17",
            "order_volume": 1,
        }
        settings = default_trade_settings() | {"max_quote_age_seconds": "0"}
        bridge = _PopupBlockedBridge(auto_fill=True)
        bridge.connect()
        st = default_symbol_state()

        def _snap_at(dt: datetime) -> MarketQuoteSnapshot:
            return MarketQuoteSnapshot(
                contract_id=_CID,
                source="CTP",
                source_instance="test",
                source_epoch=1,
                recv_seq=1,
                trading_day="2026-12-25",
                session_id="DAY",
                source_time_raw=dt.strftime("%Y%m%d|%Y%m%d|%H:%M:%S.000"),
                source_time_utc=dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
                source_precision_ns=1_000_000,
                received_mono_ns=1_000_000_000,
                received_utc_ns=int(dt.timestamp() * 1_000_000_000),
                last="2629",
                day_high="2629",
                day_low="2610",
                bid1="2629",
                ask1="2629",
                tick_size="1",
                lower_limit="2400",
                upper_limit="2800",
                open="2615",
            )

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.json")
            t0 = datetime(2026, 12, 25, 9, 10, 0, tzinfo=_BJ)
            with patch("time.time", return_value=t0.timestamp()):
                out1, res1 = run_once(
                    state=st,
                    snapshot=_snap_at(t0),
                    account=bridge.get_account(),
                    frame={"wall_time": t0.isoformat()},
                    spec=spec,
                    settings=settings,
                    bridge=bridge,
                    candle_id=t0.strftime("%Y-%m-%d %H:%M"),
                    store=store,
                    all_states={_CID: st},
                )
            self.assertIsNotNone(res1)
            self.assertEqual((res1.raw_details or {}).get("dispatch_disposition"), "PRE_SEND_RECOVERABLE")
            self.assertEqual(st.get("consecutive_rejects", 0), 0)
            self.assertFalse(st.get("day_stop", False))
            self.assertEqual(st.get("pre_send_retry_streak"), 1)

            # 1 second later: throttled by PRE_SEND_COOLDOWN (5s backoff), zero bridge calls
            t1 = t0 + timedelta(seconds=1)
            with patch("time.time", return_value=t1.timestamp()):
                out2, res2 = run_once(
                    state=st,
                    snapshot=_snap_at(t1),
                    account=bridge.get_account(),
                    frame={"wall_time": t1.isoformat()},
                    spec=spec,
                    settings=settings,
                    bridge=bridge,
                    candle_id=t1.strftime("%Y-%m-%d %H:%M"),
                    store=store,
                    all_states={_CID: st},
                )
            self.assertIsNone(res2)
            self.assertEqual(out2["decision"]["reason"], "PRE_SEND_COOLDOWN")
            self.assertEqual(format_reason_text("PRE_SEND_COOLDOWN"), "发单前终端异常冷却中，稍后自动重试")

            # After 6 seconds (past 5s backoff), bridge recovers and order goes through, resetting streak
            ok_bridge = MockBridge(auto_fill=True)
            ok_bridge.connect()
            t2 = t0 + timedelta(seconds=6)
            with patch("time.time", return_value=t2.timestamp()):
                out3, res3 = run_once(
                    state=st,
                    snapshot=_snap_at(t2),
                    account=ok_bridge.get_account(),
                    frame={"wall_time": t2.isoformat()},
                    spec=spec,
                    settings=settings,
                    bridge=ok_bridge,
                    candle_id=t2.strftime("%Y-%m-%d %H:%M"),
                    store=store,
                    all_states={_CID: st},
                )
            self.assertEqual(out3["decision"]["reason"], "NORMAL_ENTRY")
            self.assertIsNotNone(res3)
            self.assertTrue(res3.ok)
            self.assertEqual(st.get("pre_send_retry_streak"), 0)
            self.assertIsNone(st.get("pre_send_cooldown_until"))


class ViewStatePopupBannerTests(unittest.TestCase):
    def test_unknown_popup_banner_surfaces_above_untracked_pos_with_clean_title(self) -> None:
        raw_err = "未知弹窗阻塞: {'hwnd': 123, 'class_name': '#32770', 'title': '免责声明及隐私政策', 'button_labels': ['确定']}"
        self.assertEqual(format_recovery_detail(raw_err), "检测到未识别弹窗（免责声明及隐私政策）")

        status = BridgeStatus(
            connected=True,
            ready=False,
            bridge_name="wh6",
            details={
                "watchdog": {
                    "paused": False,
                    "requires_manual": False,
                    "auth_blocked": False,
                    "auto_recovering": True,
                    "last_action": "UNKNOWN_POPUP_OBSERVED",
                    "last_error": raw_err,
                }
            },
        )
        banner = derive_alert_banner(
            status=status,
            warnings_by_contract={"y2705": ["UNTRACKED_POS:y2705:1"]},
            engine_running=True,
            now=datetime(2026, 12, 25, 9, 30, tzinfo=_BJ),
        )
        self.assertTrue(banner.visible)
        self.assertEqual(banner.runtime_state, "DEGRADED")
        self.assertIn("免责声明及隐私政策", banner.text)
        self.assertIn("下单受阻", banner.text)
        self.assertNotIn("无需人工操作", banner.text)


class WorkbenchRejectLogThrottleTests(unittest.TestCase):
    def test_identical_rejections_within_60s_are_collapsed_and_summarized(self) -> None:
        from types import SimpleNamespace
        from workbench.app import StrategyWorkbench

        logs: list[str] = []
        recorded: list[tuple[str, str]] = []
        fake_win = SimpleNamespace(
            _workspace_view=SimpleNamespace(
                selected_contract_id=lambda: None,
                update_symbol_row=lambda *_a, **_kw: None,
            ),
            _engine_ctrl=SimpleNamespace(is_running=lambda: True),
            _latest_events={},
            _row_by_contract={},
            _config_service=SimpleNamespace(find_symbol=lambda _cid: {}),
            _last_reject_log={},
            _last_logged_reason={},
            _last_day_stop_state={},
            _latest_warnings={},
            _last_logged_warnings={},
            _positions_unavailable_streak=0,
            _positions_unavailable_warned=False,
            _record_important_event=lambda cid, msg, **_kw: recorded.append((cid, msg)),
            append_log=lambda text: logs.append(text),
            _refresh_selected_detail=lambda *_a, **_kw: None,
            _refresh_strategy_state_table=lambda *_a, **_kw: None,
            _refresh_alert_banner=lambda *_a, **_kw: None,
            _refresh_orders_positions=lambda *_a, **_kw: None,
            _notify_dingtalk_event=lambda *_a, **_kw: None,
        )
        rej = ExecutionResult(
            ok=False,
            status=OrderStatus.REJECTED,
            reason="RECOVERY_EXHAUSTED:S01_PREPARE:检测到未识别弹窗: 窗口类=#32770, 标题=测试窗",
            contract=_CID,
        )
        ev = {
            "contract_id": _CID,
            "outcome": {"decision": {"reason": "NORMAL_ENTRY"}},
            "exec_result": rej,
            "strategy_state": {},
        }
        clock = {"t": 100.0}
        with patch("workbench.app.time.monotonic", side_effect=lambda: clock["t"]):
            StrategyWorkbench._on_tick_events(fake_win, [ev])
            clock["t"] = 105.0
            StrategyWorkbench._on_tick_events(fake_win, [ev])
            clock["t"] = 110.0
            StrategyWorkbench._on_tick_events(fake_win, [ev])
            self.assertEqual(len(logs), 1)
            self.assertEqual(len(recorded), 1)

            # After 60s window expires, emits summary with collapsed count=2
            clock["t"] = 165.0
            StrategyWorkbench._on_tick_events(fake_win, [ev])
            self.assertEqual(len(logs), 2)
            self.assertIn("已折叠 2 次", logs[-1])

            # Non-rejected execution always logs immediately and clears throttle
            filled = ExecutionResult(ok=True, status=OrderStatus.FILLED, reason="FILLED", contract=_CID)
            ev_ok = {
                "contract_id": _CID,
                "outcome": {"decision": {"reason": "NORMAL_ENTRY"}},
                "exec_result": filled,
                "strategy_state": {},
            }
            clock["t"] = 166.0
            StrategyWorkbench._on_tick_events(fake_win, [ev_ok])
            self.assertEqual(len(logs), 3)
            self.assertEqual(fake_win._last_reject_log, {})


if __name__ == "__main__":
    unittest.main()
