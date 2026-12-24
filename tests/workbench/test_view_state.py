"""Zero-Qt unit tests for workbench.view_state projections."""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from contracts import (
    AccountConnectionReport,
    AccountConnectionState,
    AccountSnapshot,
    BridgeStatus,
    Order,
    OrderStatus,
    Position,
    Trade,
)
from workbench.view_state import (
    DISCONNECTED_FUNDS_STRIP,
    compute_symbol_metrics,
    derive_account_banner,
    derive_alert_banner,
    derive_bridge_banner,
    derive_diagnostics_rows,
    derive_feed_banner,
    derive_funds_strip,
    derive_order_rows,
    derive_position_rows,
    derive_selected_explanation,
    derive_session_rows,
    derive_strategy_state_rows,
    derive_symbol_row_update,
    derive_symbols_tables,
    derive_trade_rows,
    fmt_focus,
    fmt_price,
)

_BJ = timezone(timedelta(hours=8))


class ViewStateZeroQtTests(unittest.TestCase):
    def test_view_state_and_models_have_no_pyside6_imports(self) -> None:
        src_root = Path(__file__).resolve().parents[2] / "src" / "workbench"
        for rel in ("view_state.py", "services/models.py"):
            tree = ast.parse((src_root / rel).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(alias.name.startswith("PySide6"), f"{rel} imports {alias.name}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    self.assertFalse(node.module.startswith("PySide6"), f"{rel} imports {node.module}")

    def test_fmt_price_focus_and_selected_explanation_levels(self) -> None:
        self.assertEqual(fmt_price(None), "--")
        self.assertEqual(fmt_price("0.00"), "0")
        self.assertEqual(fmt_price("4010.500"), "4010.5")

        spec = {
            "contract_id": "CFFEX.IF2701",
            "name": "沪深300",
            "enabled": True,
            "open_offset": "20",
            "stop_offset": "10",
            "profit_offset": "30",
            "multiplier": "10",
            "order_volume": 2,
        }
        self.assertEqual(fmt_focus(None, {}, spec), "开±20 / 止10 / 盈30")
        self.assertIn("多 4015", fmt_focus("4010", {"LONG": "4015", "SHORT": "3975"}, spec))
        self.assertIn("空 3975", fmt_focus("3980", {"LONG": "4015", "SHORT": "3975"}, spec))

        geom, summary = compute_symbol_metrics(spec)
        self.assertEqual(geom, "30")
        self.assertIn("单次止损=200.0元", summary)

        exp_long = derive_selected_explanation(
            spec,
            {
                "last": "4018",
                "bid1": "4017.8",
                "ask1": "4018.2",
                "quote_time": "2026-12-21T01:30:05+00:00",
                "trigger_prices": {"LONG": "4015", "SHORT": "3975"},
                "outcome": {"decision": {"reason": "HOLDING"}},
                "strategy_state": {
                    "position": {"direction": "LONG", "qty": 2, "theory": "4015", "stop": "10", "profit": "30"}
                },
            },
            None,
            engine_running=True,
        )
        self.assertIn("止损 4005", exp_long.fields["持仓 / 止损 / 止盈"])
        self.assertIn("止盈 4045", exp_long.fields["持仓 / 止损 / 止盈"])
        self.assertEqual(exp_long.fields["行情时间"], "09:30:05")

        exp_short = derive_selected_explanation(
            spec,
            {
                "last": "3970",
                "trigger_prices": {"LONG": "4015", "SHORT": "3975"},
                "outcome": {"decision": {"reason": "HOLDING"}},
                "strategy_state": {
                    "position": {"direction": "SHORT", "qty": 1, "theory": "3975", "stop": "10", "profit": "30"}
                },
            },
            None,
            engine_running=True,
        )
        self.assertIn("止损 3985", exp_short.fields["持仓 / 止损 / 止盈"])
        self.assertIn("止盈 3945", exp_short.fields["持仓 / 止损 / 止盈"])
        self.assertEqual(exp_short.fields["行情时间"], "未知")

    def test_derive_account_bridge_feed_and_funds_banners(self) -> None:
        rep_ok = AccountConnectionReport(
            state=AccountConnectionState.CONNECTED,
            account_connected=True,
            trading_ready=True,
            account_id="151***896",
            message="ok",
        )
        banner_ok = derive_account_banner(rep_ok, "wh6")
        self.assertEqual(banner_ok.conn_state, "ok")
        self.assertEqual(banner_ok.pill_text, "WH6 · 151***896")
        self.assertFalse(banner_ok.should_reset_funds)

        rep_partial = AccountConnectionReport(
            state=AccountConnectionState.PARTIAL,
            account_connected=True,
            trading_ready=False,
            account_id="151***896",
            message="窗口未打开",
        )
        banner_partial = derive_account_banner(rep_partial, "wh6")
        self.assertEqual(banner_partial.conn_state, "warn")
        self.assertFalse(banner_partial.should_reset_funds)

        rep_disc = AccountConnectionReport(
            state=AccountConnectionState.DISCONNECTED,
            account_connected=False,
            trading_ready=False,
            message="未启动",
        )
        banner_disc = derive_account_banner(rep_disc, "wh6")
        self.assertEqual(banner_disc.conn_state, "error")
        self.assertTrue(banner_disc.should_reset_funds)

        st = BridgeStatus(connected=True, ready=True, bridge_name="mock", account_id="ACC-1")
        snap = AccountSnapshot(
            captured_at="2026-12-18T10:00:00+08:00",
            equity=Decimal("500000"),
            available=Decimal("450000"),
            margin=Decimal("50000"),
            frozen_margin=Decimal("0"),
            risk_ratio=Decimal("0.1"),
            current_contract="IF2701",
            positions=[
                Position(
                    contract="CFFEX.IF2701",
                    direction="LONG",
                    total_qty=2,
                    today_qty=2,
                    yesterday_qty=0,
                    avg_price=Decimal("4000"),
                )
            ],
            orders=[
                Order(
                    order_id="O1",
                    contract="CFFEX.IF2701",
                    side="BUY",
                    offset="OPEN",
                    quantity=1,
                    filled_quantity=0,
                    price=Decimal("4000"),
                    status=OrderStatus.SUBMITTED,
                    submitted_at="10:00:00",
                )
            ],
            trades=[
                Trade(
                    trade_id="T1",
                    order_id="O1",
                    contract="CFFEX.IF2701",
                    side="BUY",
                    offset="OPEN",
                    quantity=1,
                    price=Decimal("4000"),
                    traded_at="10:00:01",
                )
            ],
        )
        b_ok = derive_bridge_banner(st, snapshot=snap)
        self.assertEqual(b_ok.dot_state, "ok")
        self.assertIn("IF2701", b_ok.text)
        b_err = derive_bridge_banner(st, error="boom")
        self.assertEqual(b_err.dot_state, "error")

        self.assertEqual(derive_feed_banner({"state": "RUNNING", "mailbox": {"received_count": 42}}).dot_state, "ok")
        self.assertEqual(derive_feed_banner({"state": "STOPPED"}).dot_state, "idle")

        self.assertEqual(derive_funds_strip(None), DISCONNECTED_FUNDS_STRIP)
        funds = derive_funds_strip(snap)
        self.assertIn("500000", funds.funds_text)
        self.assertIn("50000", funds.margin_text)

        self.assertEqual(derive_position_rows(snap)[0][0], "CFFEX.IF2701")
        self.assertEqual(derive_order_rows(snap)[0][7], "O1")
        self.assertEqual(derive_trade_rows(snap)[0][6], "T1")

    def test_derive_symbols_explanation_states_sessions_and_diagnostics(self) -> None:
        symbols = [
            {
                "name": "沪深300",
                "contract_id": "CFFEX.IF2701",
                "wh6_code": "IF2701",
                "enabled": True,
                "open_offset": "12",
                "stop_offset": "1.6",
                "profit_offset": "2.0",
                "order_volume": 1,
                "multiplier": "300",
            }
        ]
        ev = {
            "contract_id": "CFFEX.IF2701",
            "last": "4010.0",
            "bid1": "4009.8",
            "ask1": "4010.2",
            "trigger_prices": {"LONG": "4015.0", "SHORT": "3975.0"},
            "geometry_limit": "22.4",
            "amplitude": "10.0",
            "outcome": {"decision": {"reason": "TRIGGER_NOT_REACHED"}},
            "strategy_state": {
                "position": None,
                "day_stop": False,
                "net_loss": "0",
                "stop_streak": 0,
                "daily_orders_count": 1,
                "pending_order": None,
            },
        }
        proj = derive_symbols_tables(symbols, {"CFFEX.IF2701": ev}, {}, engine_running=True)
        self.assertEqual(proj.enabled_count, 1)
        self.assertEqual(proj.main_rows[0].cells[1], "4010")
        self.assertEqual(proj.row_by_contract["CFFEX.IF2701"], 0)

        upd = derive_symbol_row_update(symbols[0], ev, engine_running=True)
        self.assertEqual(upd[0], "4010")
        self.assertEqual(upd[3], "等待触发")

        exp = derive_selected_explanation(symbols[0], ev, None, engine_running=True)
        self.assertEqual(exp.fields["多头触发"], "4015")
        self.assertIn("价格尚未到达多/空触发线", exp.reason_text)

        st_rows = derive_strategy_state_rows(symbols, {"CFFEX.IF2701": ev}, {})
        self.assertEqual(st_rows[0][1], "空仓")

        sess_rows = derive_session_rows(symbols, datetime(2026, 12, 18, 10, 0, tzinfo=_BJ))
        self.assertEqual(sess_rows[0][1], "CFFEX.IF2701")

        diag_rows = dict(
            derive_diagnostics_rows(
                status=BridgeStatus(connected=True, ready=True, bridge_name="mock", account_id="ACC-1"),
                report=None,
                config={"ctp_front": "tcp://1.2.3.4:1", "broker_id": "9999"},
                calendar_diagnostic="未配置",
                last_feed_status={"state": "STOPPED"},
            )
        )
        self.assertEqual(diag_rows["执行模式"], "实单执行 (LIVE)")
        self.assertEqual(diag_rows["用户账户连接状态"], "待检测")

    def test_derive_alert_banner_hides_action_buttons_when_no_manual_action_needed(self) -> None:
        # 1. RECOVERING (watchdog auto_recovering): no reconcile or resume button
        recovering_wd = BridgeStatus(
            connected=False,
            ready=False,
            bridge_name="wh6",
            details={"watchdog": {"auto_recovering": True, "last_error": "未找到运行中的 mytrader_wh.exe 进程"}},
        )
        alert_rec = derive_alert_banner(status=recovering_wd, engine_running=False)
        self.assertTrue(alert_rec.visible)
        self.assertEqual(alert_rec.runtime_state, "RECOVERING")
        self.assertIn("无需人工操作", alert_rec.text)
        self.assertFalse(alert_rec.can_reconcile_now)
        self.assertFalse(alert_rec.can_resume_pause)

        # 2. RECOVERING (report not trading_ready while engine running): no reconcile button
        not_ready = AccountConnectionReport(
            state=AccountConnectionState.DISCONNECTED,
            account_connected=False,
            trading_ready=False,
            message="连接中断",
        )
        alert_rep = derive_alert_banner(
            status=BridgeStatus(connected=True, ready=False, bridge_name="wh6"),
            report=not_ready,
            engine_running=True,
        )
        self.assertEqual(alert_rep.runtime_state, "RECOVERING")
        self.assertFalse(alert_rep.can_reconcile_now)
        self.assertFalse(alert_rep.can_resume_pause)

        # 3. DEGRADED with only STATE_PERSIST_FAILED: reconciling account snapshot won't fix disk write failure
        alert_persist = derive_alert_banner(
            status=BridgeStatus(connected=True, ready=True, bridge_name="wh6"),
            warnings_by_contract={"SHFE.ag2702": ["STATE_PERSIST_FAILED:disk_full"]},
            engine_running=True,
        )
        self.assertEqual(alert_persist.runtime_state, "DEGRADED")
        self.assertFalse(alert_persist.can_reconcile_now)
        self.assertFalse(alert_persist.can_resume_pause)

        # 4. DEGRADED with UNTRACKED_POS: translated Chinese + [W101], NO reconcile button (cannot clear untracked pos)
        alert_untracked = derive_alert_banner(
            status=BridgeStatus(connected=True, ready=True, bridge_name="wh6"),
            warnings_by_contract={"SHFE.ru2705": ["UNTRACKED_POS:SHFE.ru2705:1"]},
            engine_running=True,
            now=datetime(2026, 12, 22, 0, 37, 51, tzinfo=_BJ),
        )
        self.assertEqual(alert_untracked.runtime_state, "DEGRADED")
        self.assertFalse(alert_untracked.can_reconcile_now)
        self.assertFalse(alert_untracked.can_resume_pause)
        self.assertIn("[W101]", alert_untracked.text)
        self.assertIn("未托管持仓", alert_untracked.text)
        self.assertIn("休盘/收盘", alert_untracked.text)
        self.assertIn("UNTRACKED_POS:SHFE.ru2705:1", alert_untracked.tooltip)

        # 4b. UNTRACKED_POS during active session gives terminal handling hint (no closed wording)
        alert_untracked_open = derive_alert_banner(
            status=BridgeStatus(connected=True, ready=True, bridge_name="wh6"),
            warnings_by_contract={"SHFE.ru2705": ["UNTRACKED_POS:SHFE.ru2705:1"]},
            engine_running=True,
            now=datetime(2026, 12, 22, 10, 0, 0, tzinfo=_BJ),
        )
        self.assertIn("[W101]", alert_untracked_open.text)
        self.assertNotIn("休盘/收盘", alert_untracked_open.text)
        self.assertIn("交易终端核对处理", alert_untracked_open.text)
        self.assertFalse(alert_untracked_open.can_reconcile_now)

        # 4c. Running with UNKNOWN pending order: auto-reconcile runs continuously -> hide reconcile button
        alert_unk_running = derive_alert_banner(
            status=BridgeStatus(connected=True, ready=True, bridge_name="wh6"),
            saved_states={"SHFE.ag2702": {"pending_order": {"status": "UNKNOWN", "send_state": "UNKNOWN"}}},
            engine_running=True,
        )
        self.assertEqual(alert_unk_running.runtime_state, "DEGRADED")
        self.assertIn("[W104]", alert_unk_running.text)
        self.assertFalse(alert_unk_running.can_reconcile_now)

        # 4d. Stopped with pending order: reconcile button IS shown (only meaningful manual reconcile case)
        alert_stopped_pending = derive_alert_banner(
            status=BridgeStatus(connected=True, ready=True, bridge_name="wh6"),
            saved_states={"SHFE.ag2702": {"pending_order": {"status": "SUBMITTED", "send_state": "NATIVE_SEEN"}}},
            engine_running=False,
        )
        self.assertEqual(alert_stopped_pending.runtime_state, "NORMAL")
        self.assertTrue(alert_stopped_pending.can_reconcile_now)

        # 4e. Unknown warning code falls back safely with [W999] and keeps raw code in tooltip
        from workbench.reasons import format_recovery_detail, format_warning_text

        disp_unk, tip_unk = format_warning_text("SHFE.ag2702", "SOME_FUTURE_CODE:1")
        self.assertIn("[W999]", disp_unk)
        self.assertIn("SOME_FUTURE_CODE:1", tip_unk)
        self.assertEqual(format_recovery_detail("IDLE_WAIT_STRATEGY_START"), "等待启动策略后自动连接终端")

        alert_multi = derive_alert_banner(
            status=BridgeStatus(connected=True, ready=True, bridge_name="wh6"),
            warnings_by_contract={"SHFE.ag2702": ["UNTRACKED_POS:SHFE.ag2702:1", "PENDING_AMBIGUOUS:SHFE.ag2702:2"]},
            engine_running=True,
            now=datetime(2026, 12, 22, 10, 0, 0, tzinfo=_BJ),
        )
        self.assertIn("[W101]", alert_multi.text)
        self.assertIn("[W102]", alert_multi.text)
        self.assertFalse(alert_multi.can_reconcile_now)
        self.assertIn("PENDING_AMBIGUOUS:SHFE.ag2702:2", alert_multi.tooltip)

        # 4f. RECOVERING translates report.state.value into Chinese
        not_ready_rec = AccountConnectionReport(
            state=AccountConnectionState.PARTIAL,
            account_connected=True,
            trading_ready=False,
            message="窗口未打开",
        )
        alert_rec_cn = derive_alert_banner(
            status=BridgeStatus(connected=True, ready=True, bridge_name="wh6"),
            report=not_ready_rec,
            engine_running=True,
        )
        self.assertIn("部分就绪", alert_rec_cn.text)
        self.assertNotIn("(PARTIAL)", alert_rec_cn.text)

        # 5. MANUAL_REQUIRED: resume button shown, can_reconcile_now stays False
        mismatch = AccountConnectionReport(
            state=AccountConnectionState.ACCOUNT_MISMATCH,
            account_connected=False,
            trading_ready=False,
            message="账号不一致",
        )
        alert_manual = derive_alert_banner(
            status=BridgeStatus(connected=True, ready=False, bridge_name="wh6"),
            report=mismatch,
            engine_running=False,
        )
        self.assertEqual(alert_manual.runtime_state, "MANUAL_REQUIRED")
        self.assertTrue(alert_manual.can_resume_pause)
        self.assertFalse(alert_manual.can_reconcile_now)

        # 6. Stopped with position only (no pending order): reminder shown, no reconcile button
        snap_pos = AccountSnapshot(
            captured_at="2026-12-21T18:54:00+08:00",
            positions=[Position(contract="SHFE.ag2702", direction="LONG", total_qty=1, today_qty=1, yesterday_qty=0)],
        )
        alert_stopped = derive_alert_banner(
            status=BridgeStatus(connected=True, ready=True, bridge_name="wh6"),
            snapshot=snap_pos,
            engine_running=False,
        )
        self.assertTrue(alert_stopped.visible)
        self.assertEqual(alert_stopped.runtime_state, "NORMAL")
        self.assertFalse(alert_stopped.can_reconcile_now)
        self.assertFalse(alert_stopped.can_resume_pause)


if __name__ == "__main__":
    unittest.main()
