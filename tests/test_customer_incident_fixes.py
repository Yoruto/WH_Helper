"""Regression tests for customer log & config incident fixes (2026-12-28)."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bridges.wh6.status import parse_wh6_order_status
from bridges.wh6.ui_tree.popup_guard import DialogObservation, PopupGuard, classify_popup
from bridges.wh6.ui_tree.schema import PopupCategory, load_ui_map
from contracts import AccountSnapshot, BridgeError, OrderStatus, Position
from strategy_core.runtime.config_diagnostics import diagnose_config_combinations
from strategy_core.runtime.order_dispatch import _dispatch_close
from strategy_core.runtime.runner import default_symbol_state
from workbench.reasons import format_warning_text


class _PreSendFailBridge:
    dry_run = False
    supports_explicit_close_offset = False

    def __init__(self, fail: bool = True) -> None:
        self.fail = fail
        self.submit_calls = 0

    def submit_order(self, intent, *, before_send_boundary=None, check_execution_allowed=None):
        self.submit_calls += 1
        if self.fail:
            raise BridgeError(
                "RECOVERY_EXHAUSTED:S02_CONTRACT:目标输入框焦点校验失败（前景窗口非 WH6），已中止输入",
                code="E_WH6_PRE_SEND",
                send_possible=False,
            )
        from contracts import ExecutionResult

        return ExecutionResult(
            ok=True,
            status=OrderStatus.FILLED,
            reason="FILLED",
            order_id="OID-1",
            client_order_id=intent.client_order_id,
            contract=intent.contract,
        )


class CustomerIncidentFixesTests(unittest.TestCase):
    def test_cpu_status_report_popup_auto_dismisses_via_wm_close(self) -> None:
        ui_map = load_ui_map()
        obs = DialogObservation(
            hwnd=1001,
            title="CPU状态报告",
            class_name="#32770",
            body_texts=("程序运行时间较长，请注意CPU占用",),
            buttons={},
            is_modal_blocking=True,
        )
        dec = classify_popup(obs, ui_map.popup_rules)
        self.assertEqual(dec.category, PopupCategory.SAFE_DISMISS)
        self.assertEqual(dec.rule_name, "safe_cpu_status_report")
        self.assertEqual(dec.action, "DISMISS")
        self.assertIsNone(dec.dismiss_button)

        # Even if unrelated Button-class child controls exist, never click them; pass None -> WM_CLOSE.
        obs_with_child = DialogObservation(
            hwnd=1002,
            title="CPU状态报告",
            class_name="#32770",
            body_texts=("CPU占用",),
            buttons={"查看详情": 2001},
            is_modal_blocking=True,
        )
        dismissed_calls: list[tuple[int, str | None]] = []

        def _fake_dismiss(dlg: DialogObservation, btn: str | None) -> bool:
            dismissed_calls.append((dlg.hwnd, btn))
            return True

        guard = PopupGuard(ui_map, dismiss_fn=_fake_dismiss)
        decisions = guard.sweep([obs, obs_with_child])
        self.assertEqual(dismissed_calls, [(1001, None), (1002, None)])
        self.assertIsNone(PopupGuard.has_blocking_alert(decisions))

    def test_wh6_order_status_recognizes_baosong(self) -> None:
        self.assertEqual(parse_wh6_order_status("报送"), OrderStatus.SUBMITTED)
        self.assertEqual(parse_wh6_order_status("ORDER:报送:2L3Z101434"), OrderStatus.SUBMITTED)
        self.assertEqual(parse_wh6_order_status("ORDER:报送:"), OrderStatus.UNKNOWN)

    def test_unmatched_open_cancel_warning_text_reflects_outcome(self) -> None:
        rej, _ = format_warning_text("CZCE.CJ705", "UNMATCHED_OPEN_CANCEL:2L3Z398572:REJECTED")
        self.assertIn("被拒绝", rej)
        self.assertIn("2L3Z398572", rej)
        self.assertNotIn("已撤除未匹配的开仓委托", rej)

        unk, _ = format_warning_text("CZCE.CJ705", "UNMATCHED_OPEN_CANCEL:2L3Z398572:UNKNOWN")
        self.assertIn("待核对", unk)

        fld, _ = format_warning_text("CZCE.CJ705", "UNMATCHED_OPEN_CANCEL:2L3Z398572:FILLED")
        self.assertIn("已成交", fld)

        ok, _ = format_warning_text("CZCE.CJ705", "UNMATCHED_OPEN_CANCEL:2L3Z398572:CANCELED")
        self.assertIn("已撤除未匹配的开仓委托", ok)

    def test_config_diagnostics_warns_below_exchange_min_open_volume(self) -> None:
        diags = diagnose_config_combinations(
            {},
            [
                {
                    "contract_id": "GFEX.ps2704",
                    "enabled": True,
                    "order_volume": 1,
                    "tick_size": "5",
                    "multiplier": "3",
                },
                {
                    "contract_id": "GFEX.ps2705",
                    "enabled": True,
                    "order_volume": 5,
                    "tick_size": "5",
                    "multiplier": "3",
                },
                {
                    "contract_id": "GFEX.ps2706",
                    "enabled": False,
                    "order_volume": 1,
                    "tick_size": "5",
                    "multiplier": "3",
                },
            ],
        )
        min_diags = [d for d in diags if d["code"] == "ORDER_VOLUME_BELOW_EXCHANGE_MIN"]
        self.assertEqual(len(min_diags), 1)
        self.assertEqual(min_diags[0]["level"], "warning")
        self.assertEqual(min_diags[0]["contracts"], ["GFEX.ps2704"])
        self.assertIn("5手", min_diags[0]["message"])
        self.assertIn("自动按最小开仓手数", min_diags[0]["message"])

    def test_lots_lifts_fixed_and_auto_volume_to_exchange_min_open(self) -> None:
        from strategy_core.dsv.transition import _lots

        settings = {
            "max_volume": 30,
            "max_risk_ratio": "0.85",
            "total_margin_cap": "0.7",
            "risk_per_trade_ratio": "0.002",
            "aggressive_mode": False,
            "min_one_lot_fallback": True,
        }
        ps_spec = {"contract_id": "GFEX.ps2704", "order_volume": 1, "stop_offset": "220"}
        # Affordable -> lifted from 1 to 5
        self.assertEqual(
            _lots({"available": "100000", "margin_per_lot": "15000", "multiplier": "3"}, settings, ps_spec, 1),
            5,
        )
        # Only enough margin for 4 lots -> return 0 (do not send invalid <5 lot order)
        self.assertEqual(
            _lots({"available": "60000", "margin_per_lot": "15000", "multiplier": "3"}, settings, ps_spec, 1),
            0,
        )
        # Fixed volume above minimum is kept
        ps_spec_6 = {"contract_id": "GFEX.ps2704", "order_volume": 6, "stop_offset": "220"}
        self.assertEqual(
            _lots({"available": "200000", "margin_per_lot": "15000", "multiplier": "3"}, settings, ps_spec_6, 1),
            6,
        )
        # Standard contract without special min remains 1
        m_spec = {"contract_id": "DCE.m2705", "order_volume": 1, "stop_offset": "7"}
        self.assertEqual(
            _lots({"available": "10000", "margin_per_lot": "5000", "multiplier": "10"}, settings, m_spec, 1),
            1,
        )
        # Auto sizing (order_volume=0) where risk_quantity=1 < min_open=5 lifts to 5 if affordable within budget
        ps_auto = {"contract_id": "GFEX.ps2704", "order_volume": 0, "stop_offset": "220"}
        market_auto = {
            "available": "500000",
            "equity": "500000",
            "risk_ratio": "0",
            "margin": "0",
            "frozen_margin": "0",
            "pending_margin": "0",
            "symbol_margin": "0",
            "margin_per_lot": "15000",
            "multiplier": "3",
        }
        self.assertEqual(_lots(market_auto, settings, ps_auto, 1), 5)
        market_auto_tight = dict(market_auto, available="60000")
        self.assertEqual(_lots(market_auto_tight, settings, ps_auto, 1), 0)
        # Auto sizing where budget itself yields 0 lots with min_one_lot_fallback -> 0 if <5 lots affordable
        market_auto_zero = dict(market_auto, equity="50000", available="50000")
        self.assertEqual(_lots(market_auto_zero, settings, ps_auto, 1), 0)

    def test_qualify_contract_id_and_wh6_position_normalization(self) -> None:
        from bridges.wh6.bridge import normalize_wh6_positions
        from contracts.instruments import qualify_contract_id

        self.assertEqual(qualify_contract_id("y2705"), "DCE.y2705")
        self.assertEqual(qualify_contract_id("SR705"), "CZCE.SR705")
        self.assertEqual(qualify_contract_id("ps2704"), "GFEX.ps2704")
        self.assertEqual(qualify_contract_id("DCE.y2705"), "DCE.y2705")
        self.assertEqual(qualify_contract_id("ZZZ999"), "ZZZ999")

        positions = normalize_wh6_positions(
            [{"合约": "y2705", "方向": "多", "总仓": "1", "今仓": "1", "昨仓": "0", "开仓均价": "7800"}],
            reverse_map={},
        )
        assert positions is not None
        self.assertEqual(positions[0].contract, "DCE.y2705")

    def test_exit_retry_skips_pre_open_auction_when_participate_auction_disabled(self) -> None:
        from decimal import Decimal
        from strategy_core.runtime.runner import run_once

        state = default_symbol_state()
        state["trading_day"] = "2026-12-25"
        state["position"] = {
            "direction": "LONG",
            "quantity": 1,
            "theory": "2630",
            "stop": "6",
            "profit": "15",
            "exit_target": 0,
            "remaining": 1,
            "active_qty": 1,
        }
        bridge = _PreSendFailBridge(fail=False)
        account = AccountSnapshot(
            captured_at="2026-12-25T08:55:17+08:00",
            equity=Decimal("100000"),
            available=Decimal("90000"),
            positions=[
                Position(
                    contract="SHFE.ao2702",
                    direction="LONG",
                    total_qty=1,
                    today_qty=0,
                    yesterday_qty=1,
                    avg_price=Decimal("2630"),
                )
            ],
            orders=[],
            trades=[],
            extra={"positions_complete": True, "orders_complete": True},
        )
        spec = {
            "contract_id": "SHFE.ao2702",
            "tick_size": "1",
            "multiplier": "20",
            "open_offset": "17",
            "stop_offset": "6",
            "profit_offset": "15",
            "order_volume": 1,
            "enabled": True,
        }
        settings = {"participate_auction": False, "exit_retry_cooldown_seconds": 0}

        # At 08:55:17 (inside 08:55~09:00 auction window) -> skipped with AUCTION_DISABLED
        out_auc, res_auc = run_once(
            state=state,
            snapshot=None,
            account=account,
            frame={"wall_time": "2026-12-25T08:55:17+08:00"},
            spec=spec,
            settings=settings,
            bridge=bridge,
            session_open="2026-12-25T09:00:00+08:00",
            session_close="2026-12-25T15:00:00+08:00",
            multiplier="20",
            contract_id="SHFE.ao2702",
            allow_entry=False,
        )
        self.assertEqual(out_auc["decision"]["reason"], "AUCTION_DISABLED")
        self.assertIsNone(res_auc)
        self.assertEqual(bridge.submit_calls, 0)

        # At 09:00:00 (continuous trading open) -> dispatches EXIT_RETRY
        out_open, res_open = run_once(
            state=state,
            snapshot=None,
            account=account,
            frame={"wall_time": "2026-12-25T09:00:00+08:00"},
            spec=spec,
            settings=settings,
            bridge=bridge,
            session_open="2026-12-25T09:00:00+08:00",
            session_close="2026-12-25T15:00:00+08:00",
            multiplier="20",
            contract_id="SHFE.ao2702",
            allow_entry=False,
        )
        self.assertEqual(out_open["decision"]["reason"], "EXIT_RETRY")
        self.assertIsNotNone(res_open)
        self.assertEqual(bridge.submit_calls, 1)

    def test_reduce_pre_send_backoff_throttles_and_resets_on_fill(self) -> None:
        state = default_symbol_state()
        bridge = _PreSendFailBridge(fail=True)
        from decimal import Decimal

        account = AccountSnapshot(
            captured_at="2026-12-28T09:30:00+08:00",
            equity=Decimal("100000"),
            available=Decimal("90000"),
            positions=[
                Position(
                    contract="SHFE.ao2702",
                    direction="LONG",
                    total_qty=1,
                    today_qty=1,
                    yesterday_qty=0,
                    avg_price=Decimal("2630"),
                )
            ],
            orders=[],
            trades=[],
            extra={"positions_complete": True, "orders_complete": True},
        )
        tick = {"last": "2620", "bid": "2619", "ask": "2621", "upper_limit": "2800", "lower_limit": "2400"}

        # First attempt fails pre-send -> 5s cooldown
        _, res1 = _dispatch_close(
            state=state,
            contract_id="SHFE.ao2702",
            direction="LONG",
            close_lots=1,
            trading_day="2026-12-28",
            account=account,
            tick=tick,
            bridge=bridge,
            urgent=True,
            now_ts=1000.0,
        )
        self.assertIsNotNone(res1)
        self.assertEqual(bridge.submit_calls, 1)
        self.assertEqual(state["reduce_pre_send_retry_streak"], 1)
        self.assertEqual(state["reduce_pre_send_cooldown_until"], 1005.0)

        # Within 5s -> suppressed
        intents2, res2 = _dispatch_close(
            state=state,
            contract_id="SHFE.ao2702",
            direction="LONG",
            close_lots=1,
            trading_day="2026-12-28",
            account=account,
            tick=tick,
            bridge=bridge,
            urgent=True,
            now_ts=1003.0,
        )
        self.assertEqual(intents2, [])
        self.assertIsNone(res2)
        self.assertEqual(bridge.submit_calls, 1)

        # At 5s fails again -> 10s exponential backoff
        _dispatch_close(
            state=state,
            contract_id="SHFE.ao2702",
            direction="LONG",
            close_lots=1,
            trading_day="2026-12-28",
            account=account,
            tick=tick,
            bridge=bridge,
            urgent=True,
            now_ts=1005.0,
        )
        self.assertEqual(bridge.submit_calls, 2)
        self.assertEqual(state["reduce_pre_send_retry_streak"], 2)
        self.assertEqual(state["reduce_pre_send_cooldown_until"], 1015.0)

        # After cooldown, succeeds -> clears streak and cooldown
        bridge.fail = False
        _, res4 = _dispatch_close(
            state=state,
            contract_id="SHFE.ao2702",
            direction="LONG",
            close_lots=1,
            trading_day="2026-12-28",
            account=account,
            tick=tick,
            bridge=bridge,
            urgent=True,
            now_ts=1015.0,
        )
        self.assertIsNotNone(res4)
        self.assertEqual(res4.status, OrderStatus.FILLED)
        self.assertEqual(state["reduce_pre_send_retry_streak"], 0)
        self.assertIsNone(state["reduce_pre_send_cooldown_until"])


if __name__ == "__main__":
    unittest.main()
