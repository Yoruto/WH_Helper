"""Tests for expanded non-trading popup actions, controlled single-writer state repair, and night-session enhancements."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import tempfile
import unittest

from bridges.wh6.ui_tree import DialogObservation, evaluate_safe_non_trading_dismiss, load_ui_map
from contracts import AccountSnapshot, Order, OrderStatus, Position
from strategy_core.state import StateStore, default_symbol_state, repair_persisted_state
from workbench.services.ai_supervisor import (
    AISupervisor,
    AISupervisorConfig,
    LLMResponse,
    LLMToolCall,
    SupervisorEvent,
    VALID_RUNBOOK_TOPICS,
    build_dynamic_sop_card,
    is_china_futures_trading_time_beijing,
    lookup_error_codes,
    lookup_troubleshooting_guide,
)

_BEIJING = timezone(timedelta(hours=8))


def _make_snapshot(
    *,
    positions: list[Position] | None = None,
    orders: list[Order] | None = None,
    extra: dict | None = None,
) -> AccountSnapshot:
    return AccountSnapshot(
        captured_at="2026-12-28T21:05:00+08:00",
        equity=Decimal("100000"),
        available=Decimal("80000"),
        margin=Decimal("20000"),
        positions=positions if positions is not None else [],
        orders=orders if orders is not None else [],
        extra=extra or {},
    )


class ExpandedPopupPermissionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ui_map = load_ui_map()

    def test_forced_upgrade_and_reconnect_notices_allow_confirm_or_close(self) -> None:
        upgrade_dlg = DialogObservation(
            hwnd=5001,
            title="版本强制升级",
            class_name="#32770",
            body_texts=("当前版本过低，请立即升级至最新版本以继续使用。",),
            buttons={"立即升级": 1, "确定": 2, "关闭": 3},
            is_modal_blocking=True,
        )
        for btn in ("立即升级", "确定", "关闭"):
            ok, code, _ = evaluate_safe_non_trading_dismiss(
                upgrade_dlg,
                rules=self.ui_map.popup_rules,
                method="click_button",
                button_text=btn,
            )
            self.assertTrue(ok, f"{btn} must be allowed on forced upgrade popup")
            self.assertEqual(code, "OK")

        reconnect_dlg = DialogObservation(
            hwnd=5002,
            title="系统提示",
            class_name="#32770",
            body_texts=("行情站点已切换完成，点击确定继续。",),
            buttons={"确定": 1},
            is_modal_blocking=True,
        )
        ok, code, _ = evaluate_safe_non_trading_dismiss(
            reconnect_dlg,
            rules=self.ui_map.popup_rules,
            method="click_button",
            button_text="确定",
        )
        self.assertTrue(ok)
        self.assertEqual(code, "OK")

    def test_trading_risk_auth_popups_block_confirm_buttons(self) -> None:
        for title, body in (
            ("下单确认", "确认买开 DCE.y2705 1手？"),
            ("风险提示", "账户保证金不足，存在强平风险"),
            ("身份验证", "请输入图形验证码继续登录"),
        ):
            dlg = DialogObservation(
                hwnd=5100,
                title=title,
                class_name="#32770",
                body_texts=(body,),
                buttons={"确定": 1, "取消": 2},
                is_modal_blocking=True,
            )
            ok, code, _ = evaluate_safe_non_trading_dismiss(
                dlg,
                rules=self.ui_map.popup_rules,
                method="click_button",
                button_text="确定",
            )
            self.assertFalse(ok)
            self.assertIn(code, {"E_DIALOG_FORBIDDEN", "E_DIALOG_TRADING_KEYWORD"})


class ControlledStateRepairTests(unittest.TestCase):
    def test_restore_corrupted_state_from_backup_and_from_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            store = StateStore(state_path)
            good = {"DCE.y2705": {**default_symbol_state(), "trading_day": "2026-12-28", "net_loss": "12"}}
            store.save(good, force=True)
            # Trigger rotation so state.json.bak has good copy
            store.save({**good, "DCE.p2705": default_symbol_state()}, force=True, force_backup=True)
            # Corrupt primary file
            state_path.write_text("{corrupted-json", encoding="utf-8")

            res = repair_persisted_state(state_path, action="restore_corrupted_state", reason="json corrupted")
            self.assertTrue(res["ok"])
            self.assertTrue(res["mutated"])
            reloaded = StateStore(state_path).load()
            self.assertIn("DCE.y2705", reloaded)

            # Without backups, refuse when no snapshot; rebuild safely when snapshot is provided
            for bak in store.available_backups():
                bak.unlink()
            state_path.write_text("{broken", encoding="utf-8")

            refused = repair_persisted_state(state_path, action="restore_corrupted_state", reason="no snap")
            self.assertFalse(refused["ok"])
            self.assertEqual(refused["code"], "E_STATE_NO_BACKUP_OR_SNAPSHOT")

            snap = _make_snapshot(
                positions=[
                    Position(
                        contract="DCE.y2705",
                        direction="LONG",
                        total_qty=2,
                        today_qty=2,
                        yesterday_qty=0,
                        avg_price=Decimal("7800"),
                    )
                ]
            )
            rebuilt = repair_persisted_state(
                state_path,
                action="restore_corrupted_state",
                snapshot=snap,
                configured_contracts=("DCE.y2705",),
                reason="rebuild from snapshot",
            )
            self.assertTrue(rebuilt["ok"])
            self.assertTrue(rebuilt["mutated"])
            after = StateStore(state_path).load()
            self.assertEqual(after["DCE.y2705"]["position"]["actual_qty"], 2)
            self.assertTrue(after["DCE.y2705"]["day_stop"])

    def test_archive_stuck_pending_order_safety_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            store = StateStore(state_path)
            now_ts = 1_700_000_200.0
            store.save(
                {
                    "DCE.y2705": {
                        **default_symbol_state(),
                        "pending_order": {
                            "status": "UNKNOWN",
                            "effect": "OPEN",
                            "order_id": "REAL123",
                            "submitted_at": now_ts - 120.0,
                        },
                    },
                    "DCE.p2705": {
                        **default_symbol_state(),
                        "pending_order": {
                            "status": "UNKNOWN",
                            "effect": "OPEN",
                            "submitted_at": now_ts - 10.0,
                        },
                    },
                    "SHFE.ru2705": {
                        **default_symbol_state(),
                        "pending_order": {
                            "status": "UNKNOWN",
                            "effect": "OPEN",
                            "submitted_at": now_ts - 120.0,
                        },
                    },
                },
                force=True,
            )

            empty_snap = _make_snapshot()

            # 1) Bound real order_id is strictly refused
            r_bound = repair_persisted_state(
                state_path,
                action="archive_stuck_pending_order",
                contract_id="DCE.y2705",
                snapshot=empty_snap,
                now_ts=now_ts,
            )
            self.assertFalse(r_bound["ok"])
            self.assertEqual(r_bound["code"], "E_STATE_REAL_ORDER_BOUND")

            # 2) Too fresh pending order is refused
            r_fresh = repair_persisted_state(
                state_path,
                action="archive_stuck_pending_order",
                contract_id="DCE.p2705",
                snapshot=empty_snap,
                now_ts=now_ts,
                min_stuck_seconds=60.0,
            )
            self.assertFalse(r_fresh["ok"])
            self.assertEqual(r_fresh["code"], "E_STATE_PENDING_TOO_FRESH")

            # 3) Active broker order in snapshot blocks archiving
            active_snap = _make_snapshot(
                orders=[
                    Order(
                        order_id="O99",
                        contract="SHFE.ru2705",
                        side="BUY",
                        offset="OPEN",
                        price=Decimal("15000"),
                        quantity=1,
                        filled_quantity=0,
                        status=OrderStatus.SUBMITTED,
                    )
                ]
            )
            r_active = repair_persisted_state(
                state_path,
                action="archive_stuck_pending_order",
                contract_id="SHFE.ru2705",
                snapshot=active_snap,
                now_ts=now_ts,
            )
            self.assertFalse(r_active["ok"])
            self.assertEqual(r_active["code"], "E_STATE_ACTIVE_ORDER_EXISTS")

            # 4) Unbound, old pending with clean empty snapshot succeeds and sets day_stop=True
            r_ok = repair_persisted_state(
                state_path,
                action="archive_stuck_pending_order",
                contract_id="SHFE.ru2705",
                snapshot=empty_snap,
                now_ts=now_ts,
            )
            self.assertTrue(r_ok["ok"])
            self.assertTrue(r_ok["mutated"])
            reloaded = StateStore(state_path).load()
            self.assertIsNone(reloaded["SHFE.ru2705"]["pending_order"])
            self.assertTrue(reloaded["SHFE.ru2705"]["day_stop"])
            self.assertEqual(reloaded["SHFE.ru2705"]["day_stop_reason"], "AI_REPAIR_ARCHIVED_STUCK_OPEN")

    def test_resync_and_prune_respect_same_day_risk_stops(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            store = StateStore(state_path)
            store.save(
                {
                    "DCE.y2705": {
                        **default_symbol_state(),
                        "trading_day": "2026-12-28",
                        "day_stop": True,
                        "day_stop_reason": "MAX_NET_LOSS_STOPS",
                        "position": {"direction": "LONG", "target_max_qty": 1, "actual_qty": 1},
                        "close_plan": {"status": "OPEN", "direction": "LONG"},
                    },
                    "DCE.p2705": {
                        **default_symbol_state(),
                        "trading_day": "2026-12-25",
                        "day_stop": True,
                        "day_stop_reason": "OLD_DAY",
                    },
                    "SHFE.old2601": {
                        **default_symbol_state(),
                        "trading_day": "2026-12-01",
                    },
                },
                force=True,
            )

            flat_snap = _make_snapshot()
            r_sync = repair_persisted_state(
                state_path,
                action="resync_symbol_from_snapshot",
                contract_id="DCE.y2705",
                snapshot=flat_snap,
            )
            self.assertTrue(r_sync["ok"])
            self.assertTrue(r_sync["mutated"])

            r_prune = repair_persisted_state(
                state_path,
                action="prune_orphan_or_stale_state",
                snapshot=flat_snap,
                configured_contracts=("DCE.y2705", "DCE.p2705"),
                current_trading_day="2026-12-28",
            )
            self.assertTrue(r_prune["ok"])
            self.assertTrue(r_prune["mutated"])

            after = StateStore(state_path).load()
            # Same-day real risk stop preserved while stale position/close_plan cleared
            self.assertIsNone(after["DCE.y2705"]["position"])
            self.assertIsNone(after["DCE.y2705"]["close_plan"])
            self.assertTrue(after["DCE.y2705"]["day_stop"])
            self.assertEqual(after["DCE.y2705"]["day_stop_reason"], "MAX_NET_LOSS_STOPS")
            # Cross-day stale flag rolled cleanly
            self.assertFalse(after["DCE.p2705"]["day_stop"])
            self.assertEqual(after["DCE.p2705"]["trading_day"], "2026-12-28")
            # Flat orphan removed
            self.assertNotIn("SHFE.old2601", after)


class NightSessionAndSupervisorGatingTests(unittest.TestCase):
    def test_china_futures_trading_time_windows(self) -> None:
        # Monday day & night sessions
        self.assertTrue(is_china_futures_trading_time_beijing(datetime(2026, 12, 28, 9, 0, tzinfo=_BEIJING)))
        self.assertTrue(is_china_futures_trading_time_beijing(datetime(2026, 12, 28, 14, 30, tzinfo=_BEIJING)))
        self.assertTrue(is_china_futures_trading_time_beijing(datetime(2026, 12, 28, 21, 0, tzinfo=_BEIJING)))
        self.assertTrue(is_china_futures_trading_time_beijing(datetime(2026, 12, 28, 23, 55, tzinfo=_BEIJING)))
        # Tuesday & Saturday early-morning night tail (00:00-02:35)
        self.assertTrue(is_china_futures_trading_time_beijing(datetime(2026, 12, 29, 1, 30, tzinfo=_BEIJING)))
        self.assertTrue(is_china_futures_trading_time_beijing(datetime(2027, 1, 2, 2, 30, tzinfo=_BEIJING)))
        # Off-hours maintenance & weekend
        self.assertFalse(is_china_futures_trading_time_beijing(datetime(2026, 12, 28, 19, 30, tzinfo=_BEIJING)))
        self.assertFalse(is_china_futures_trading_time_beijing(datetime(2026, 12, 29, 3, 0, tzinfo=_BEIJING)))
        self.assertFalse(is_china_futures_trading_time_beijing(datetime(2027, 1, 2, 10, 0, tzinfo=_BEIJING)))
        self.assertFalse(is_china_futures_trading_time_beijing(datetime(2027, 1, 3, 21, 0, tzinfo=_BEIJING)))

    def test_non_trading_silent_blocks_auto_monitoring_but_allows_manual_diagnose(self) -> None:
        class _Host:
            def __init__(self) -> None:
                self.in_flight = False
                self.repaired = False

            def is_update_in_progress(self) -> bool:
                return False

            def is_shutting_down(self) -> bool:
                return False

            def is_user_stopped(self) -> bool:
                return False

            def is_write_send_in_flight(self) -> bool:
                return self.in_flight

            def get_sanitized_health(self) -> dict:
                return {"healthy": False, "blocking_popup_detected": True}

            def get_sanitized_dialogs(self) -> list:
                return []

            def trigger_reconcile_now(self) -> dict:
                return {"ok": True}

            def refresh_account_snapshot(self) -> dict:
                return {"ok": True}

            def restart_ctp_worker(self) -> dict:
                return {"ok": True}

            def run_wh6_recovery_step(self) -> dict:
                return {"ok": True}

            def restart_wh6_terminal(self, reason: str) -> dict:
                return {"ok": True}

            def request_workbench_restart(self, reason: str) -> dict:
                return {"ok": True}

            def request_workbench_shutdown(self, reason: str) -> dict:
                return {"ok": True}

            def notify_operator(self, severity: str, summary: str, advice: str) -> dict:
                return {"ok": True}

            def repair_strategy_state(self, *, action: str, contract_id: str, reason: str, backup_manager) -> dict:
                del contract_id, reason, backup_manager
                self.repaired = True
                return {"ok": True, "mutated": True, "action": action}

        class _Client:
            def __init__(self, responses) -> None:
                self.responses = list(responses)
                self.calls = 0

            def chat_with_tools(self, messages, tools, *, timeout=None, model=None):
                del messages, tools, timeout, model
                self.calls += 1
                return self.responses.pop(0)

        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp)
            host = _Host()
            client = _Client(
                [
                    LLMResponse(
                        content="执行状态修复",
                        tool_calls=(
                            LLMToolCall(
                                "c1",
                                "repair_strategy_state",
                                {"action": "prune_orphan_or_stale_state", "reason": "清理陈旧状态"},
                            ),
                        ),
                    ),
                    LLMResponse(content="[TRIAGE:SELF_HEALED] 已完成受控状态修复。"),
                ]
            )
            cfg = AISupervisorConfig.parse(
                mode="active_full",
                api_key="sk-nighttest1234567890",
                non_trading_silent=True,
                stall_threshold_seconds=5.0,
            )
            mono = [100.0]
            sup = AISupervisor(
                config=cfg,
                host=host,
                local_dir=local,
                client=client,
                monotonic=lambda: mono[0],
                trading_time_fn=lambda: False,
            )

            # Outside trading hours: automated events and stall polling stay silent
            sup.notify_event(SupervisorEvent("BLOCKING_POPUP", "未知弹窗", severity="WARN"))
            self.assertIsNone(sup.poll_once())
            mono[0] = 120.0
            self.assertIsNone(sup.poll_once())
            self.assertEqual(client.calls, 0)

            # Manual diagnose_once still works outside trading hours and executes repair_strategy_state in active_full
            out = sup.diagnose_once(trigger_reason="MANUAL_USER_REQUEST")
            self.assertTrue(out.ok)
            self.assertTrue(host.repaired)

            # active_safe must reject repair_strategy_state
            client_safe = _Client(
                [
                    LLMResponse(
                        content="尝试修复状态",
                        tool_calls=(
                            LLMToolCall(
                                "c2",
                                "repair_strategy_state",
                                {"action": "prune_orphan_or_stale_state", "reason": "test"},
                            ),
                        ),
                    ),
                    LLMResponse(content="[TRIAGE:NEEDS_OPERATOR] 安全模式不允许修复状态。"),
                ]
            )
            sup_safe = AISupervisor(
                config=AISupervisorConfig.parse(mode="active_safe", api_key="sk-safetest1234567890"),
                host=host,
                local_dir=local,
                client=client_safe,
            )
            out_safe = sup_safe.diagnose_once(trigger_reason="MANUAL")
            self.assertEqual(out_safe.actions[0]["result"]["code"], "E_REQUIRES_FULL_AUTONOMY")


class RunbookAndQuickLookupTests(unittest.TestCase):
    def test_lookup_error_codes_reuses_error_catalog_dynamically(self) -> None:
        by_short = lookup_error_codes("E642")
        self.assertTrue(by_short)
        self.assertEqual(by_short[0]["key"], "E_STATE_REAL_ORDER_BOUND")
        self.assertIn("委托号", by_short[0]["title"])

        by_key = lookup_error_codes("E_WH6_LOCK_TIMEOUT")
        self.assertTrue(by_key)
        self.assertEqual(by_key[0]["code"], "E207")

    def test_lookup_troubleshooting_guide_topics_keywords_and_validation(self) -> None:
        index = lookup_troubleshooting_guide()
        self.assertTrue(index["ok"])
        self.assertEqual(tuple(index["available_topics"]), VALID_RUNBOOK_TOPICS)

        popup_guide = lookup_troubleshooting_guide(topic="popup")
        self.assertTrue(popup_guide["ok"])
        self.assertTrue(popup_guide["found"])
        self.assertEqual(popup_guide["sections"][0]["topic"], "popup")
        self.assertIn("强制版本升级", popup_guide["sections"][0]["summary"])

        kw_guide = lookup_troubleshooting_guide(keyword="2411")
        self.assertTrue(kw_guide["ok"])
        self.assertTrue(kw_guide["found"])
        self.assertTrue(any(s["topic"] == "wh6_ui" for s in kw_guide["sections"]))

        bad = lookup_troubleshooting_guide(topic="nonexistent_topic")
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["code"], "E_RUNBOOK_TOPIC_INVALID")

    def test_dynamic_sop_card_matches_fault_and_decodes_active_error_codes(self) -> None:
        card = build_dynamic_sop_card(
            "EVENT:BLOCKING_POPUP:检测到未知阻断弹窗",
            {"blocking_popup_detected": True, "last_error": "E208"},
            ["E208", "E_WH6_LOCK_TIMEOUT"],
        )
        self.assertIn("弹窗阻塞 SOP", card)
        self.assertIn("dismiss_non_trading_dialog", card)
        self.assertIn("E208", card)
        self.assertIn("E207", card)
        self.assertIn("src/bridges/wh6/", card)

    def test_supervisor_injects_dynamic_sop_and_allows_lookup_in_diagnose_only(self) -> None:
        captured_prompts: list[str] = []

        class _Host:
            def is_update_in_progress(self) -> bool:
                return False

            def is_shutting_down(self) -> bool:
                return False

            def is_user_stopped(self) -> bool:
                return False

            def is_write_send_in_flight(self) -> bool:
                return False

            def get_sanitized_health(self) -> dict:
                return {"healthy": False, "feed_state": "DISCONNECTED", "last_error": "E301"}

            def get_sanitized_dialogs(self) -> list:
                return []

            def trigger_reconcile_now(self) -> dict:
                return {"ok": True}

            def refresh_account_snapshot(self) -> dict:
                return {"ok": True}

            def restart_ctp_worker(self) -> dict:
                return {"ok": True}

            def run_wh6_recovery_step(self) -> dict:
                return {"ok": True}

            def restart_wh6_terminal(self, reason: str) -> dict:
                return {"ok": True}

            def request_workbench_restart(self, reason: str) -> dict:
                return {"ok": True}

            def request_workbench_shutdown(self, reason: str) -> dict:
                return {"ok": True}

            def notify_operator(self, severity: str, summary: str, advice: str) -> dict:
                return {"ok": True}

        class _Client:
            def __init__(self) -> None:
                self.step = 0

            def chat_with_tools(self, messages, tools, *, timeout=None, model=None):
                del tools, timeout, model
                if self.step == 0:
                    captured_prompts.append(str(messages[1]["content"]))
                    self.step += 1
                    return LLMResponse(
                        content="查阅 CTP 排障手册与错误码",
                        tool_calls=(
                            LLMToolCall(
                                "lk1",
                                "lookup_troubleshooting_guide",
                                {"topic": "ctp", "error_code": "E642"},
                            ),
                        ),
                    )
                self.step += 1
                return LLMResponse(content="[TRIAGE:DIAGNOSED_ONLY] 已按手册完成只读排查。")

        with tempfile.TemporaryDirectory() as tmp:
            sup = AISupervisor(
                config=AISupervisorConfig.parse(mode="diagnose_only", api_key="sk-diagtest1234567890"),
                host=_Host(),
                local_dir=Path(tmp),
                client=_Client(),
            )
            out = sup.diagnose_once(trigger_reason="EVENT:CTP_FEED_ERROR:DISCONNECTED")
            self.assertTrue(out.ok)
            self.assertTrue(captured_prompts)
            self.assertIn("CTP 行情异常 SOP", captured_prompts[0])
            self.assertIn("lookup_troubleshooting_guide", captured_prompts[0])
            self.assertEqual(len(out.actions), 1)
            res = out.actions[0]["result"]
            self.assertTrue(res["ok"])
            self.assertEqual(res["sections"][0]["topic"], "ctp")
            self.assertEqual(res["error_codes"][0]["key"], "E_STATE_REAL_ORDER_BOUND")


if __name__ == "__main__":
    unittest.main()
