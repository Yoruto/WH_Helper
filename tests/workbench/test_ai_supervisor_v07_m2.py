"""M2 fault-injection and unit tests for Domain A observers & Domain B safe popup dismissal."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import unittest

from bridges.wh6.recovery import redact_dialog_summary
from bridges.wh6.ui_tree import (
    DialogObservation,
    evaluate_safe_non_trading_dismiss,
    load_ui_map,
)
from workbench.services.ai_supervisor import (
    AISupervisor,
    AISupervisorConfig,
    LLMResponse,
    LLMToolCall,
    TRIAGE_SELF_HEALED,
    inspect_config_files,
    probe_ctp_endpoints,
    read_sanitized_logs,
)


class M2PopupSafetyGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ui_map = load_ui_map()

    def test_benign_notice_allows_confirm_or_close_and_blocks_trading_buttons(self) -> None:
        dlg = DialogObservation(
            hwnd=12345,
            title="版本升级提示",
            class_name="#32770",
            body_texts=("检测到新版客户端 V6.9，强制升级后继续运行，是否现在升级？",),
            buttons={"立即更新": 1001, "稍后": 1002, "确定": 1003, "买入": 1004},
            is_modal_blocking=True,
        )
        # Non-trading/non-risk/non-auth dialogs (including forced upgrades) allow AI to choose confirm or close.
        for allowed_btn in ("稍后", "确定", "立即更新"):
            ok, code, _ = evaluate_safe_non_trading_dismiss(
                dlg,
                rules=self.ui_map.popup_rules,
                method="click_button",
                button_text=allowed_btn,
            )
            self.assertTrue(ok, f"{allowed_btn} should be allowed on non-trading dialog")
            self.assertEqual(code, "OK")

        # Trading/auth action buttons and non-existent buttons remain strictly forbidden.
        for forbidden_btn in ("买入", "平仓", "不存在的按钮"):
            ok_bad, code_bad, _ = evaluate_safe_non_trading_dismiss(
                dlg,
                rules=self.ui_map.popup_rules,
                method="click_button",
                button_text=forbidden_btn,
            )
            self.assertFalse(ok_bad, f"{forbidden_btn} must be rejected")
            self.assertEqual(code_bad, "E_DIALOG_BUTTON_NOT_ALLOWED")

    def test_trading_risk_and_auth_popups_are_hard_blocked(self) -> None:
        dangerous_cases = [
            DialogObservation(
                hwnd=2001,
                title="下单确认",
                class_name="#32770",
                body_texts=("合约 rb2610 买开 1 手",),
                buttons={"确定": 1, "取消": 2},
                is_modal_blocking=True,
            ),
            DialogObservation(
                hwnd=2002,
                title="提示",
                class_name="#32770",
                body_texts=("是否确认平仓 2 手？",),
                buttons={"确定": 1, "取消": 2},
                is_modal_blocking=True,
            ),
            DialogObservation(
                hwnd=2003,
                title="警告",
                class_name="#32770",
                body_texts=("可用资金不足，无法继续操作",),
                buttons={"关闭": 1},
                is_modal_blocking=True,
            ),
            DialogObservation(
                hwnd=2004,
                title="登录验证",
                class_name="#32770",
                body_texts=("请输入图形验证码后继续登录",),
                buttons={"取消": 2},
                is_modal_blocking=True,
            ),
        ]
        for dlg in dangerous_cases:
            for method, btn in (
                ("click_button", "确定"),
                ("click_button", "取消"),
                ("click_button", "关闭"),
                ("wm_close", None),
            ):
                ok, code, _ = evaluate_safe_non_trading_dismiss(
                    dlg,
                    rules=self.ui_map.popup_rules,
                    method=method,
                    button_text=btn,
                )
                self.assertFalse(ok, f"Dangerous popup {dlg.title!r} must never pass ({method}/{btn})")
                self.assertIn(code, {"E_DIALOG_FORBIDDEN", "E_DIALOG_TRADING_KEYWORD"})

    def test_redact_dialog_summary_masks_accounts_and_secrets(self) -> None:
        dlg = DialogObservation(
            hwnd=3001,
            title="系统通知",
            class_name="#32770",
            body_texts=("尊敬的 102938475 模拟用户，password=mysecret123",),
            buttons={"我知道了": 1},
            is_modal_blocking=True,
        )
        summary = redact_dialog_summary(dlg, ui_map=self.ui_map)
        self.assertEqual(summary["hwnd"], 3001)
        self.assertTrue(summary["is_modal_blocking"])
        self.assertIn("popup_category", summary)
        joined = " ".join(summary["body_texts"])
        self.assertNotIn("102938475", joined)
        self.assertNotIn("mysecret123", joined)
        self.assertIn("10***75", joined)


class M2ObserversUnitTests(unittest.TestCase):
    def test_read_sanitized_logs_filters_and_redacts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            local_dir = Path(tmp)
            (local_dir / "workbench_runtime.log").write_text(
                "\n".join(
                    [
                        "[INFO] normal startup",
                        "[ERROR] connect failed at C:\\Users\\alice\\WH_Helper key=sk-secret1234567890ABCDEF",
                        "[WARN] account=12345678 temporary timeout",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            res = read_sanitized_logs(local_dir, source="workbench", level="ERROR", limit=10)
            self.assertTrue(res["ok"])
            self.assertEqual(res["returned"], 1)
            line = res["lines"][0]
            self.assertNotIn("alice", line)
            self.assertNotIn("sk-secret1234567890ABCDEF", line)
            self.assertIn("<USER_HOME>", line)
            self.assertIn("sk-***", line)

            bad = read_sanitized_logs(local_dir, source="../../secret")
            self.assertFalse(bad["ok"])
            self.assertEqual(bad["code"], "E_LOG_SOURCE_INVALID")

    def test_probe_ctp_endpoints_identifies_reachable_fallback(self) -> None:
        def _fake_connect(addr, timeout):
            del timeout
            host, port = addr
            if port == 30011:
                raise TimeoutError("primary unreachable")
            if port == 30012:
                return None
            raise OSError("refused")

        with tempfile.TemporaryDirectory() as tmp:
            res = probe_ctp_endpoints(
                "tcp://182.254.243.31:30011",
                ["tcp://182.254.243.31:30012", "tcp://182.254.243.31:30013"],
                flow_dir=Path(tmp),
                connect_fn=_fake_connect,
            )
            self.assertTrue(res["ok"])
            self.assertFalse(res["primary_reachable"])
            self.assertTrue(res["any_reachable"])
            self.assertEqual(res["reachable_fallbacks"], ["tcp://182.254.243.31:30012"])

    def test_inspect_config_files_checks_integrity_without_leaking_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "config").mkdir()
            (base / ".local").mkdir()
            rt = base / "config" / "runtime.json"
            rt.write_text('{"bridge": "wh6", "ctp_front": "tcp://1.2.3.4:30011"}', encoding="utf-8")
            (base / "config" / "trade.json").write_text("{}", encoding="utf-8")
            (base / "config" / "symbols.json").write_text("[]", encoding="utf-8")
            (base / ".local" / "wh6_credentials.json").write_text(
                '{"account": "99887766", "password": "topsecretpassword"}',
                encoding="utf-8",
            )
            res = inspect_config_files(
                base_dir=base,
                config_path=rt,
                config={
                    "bridge": "wh6",
                    "ctp_front": "tcp://1.2.3.4:30011",
                    "ctp_front_fallbacks": ["tcp://1.2.3.4:30012"],
                    "trade_file": "config/trade.json",
                    "symbols_file": "config/symbols.json",
                    "bridges": {"wh6": {"credentials_file": ".local/wh6_credentials.json"}},
                },
            )
            dumped = json.dumps(res, ensure_ascii=False)
            self.assertTrue(res["ok"])
            self.assertTrue(res["wh6"]["credentials_file_exists"])
            self.assertEqual(res["ctp_front_fallbacks_count"], 1)
            self.assertNotIn("99887766", dumped)
            self.assertNotIn("topsecretpassword", dumped)


class M2SupervisorEndToEndPopupTests(unittest.TestCase):
    def test_active_full_dismisses_benign_popup_and_writes_suggestion_while_safe_blocks(self) -> None:
        ui_map = load_ui_map()

        class _PopupHost:
            def __init__(self) -> None:
                self.popup_open = True
                self.dialog = DialogObservation(
                    hwnd=9001,
                    title="行情公告",
                    class_name="#32770",
                    body_texts=("周末服务器例行维护通知",),
                    buttons={"我知道了": 1, "确定": 2},
                    is_modal_blocking=True,
                )

            def is_update_in_progress(self) -> bool:
                return False

            def is_shutting_down(self) -> bool:
                return False

            def is_user_stopped(self) -> bool:
                return False

            def is_write_send_in_flight(self) -> bool:
                return False

            def get_sanitized_health(self) -> dict[str, object]:
                return {
                    "bridge_name": "wh6",
                    "connected": True,
                    "engine_running": True,
                    "healthy": not self.popup_open,
                    "blocking_popup_detected": self.popup_open,
                }

            def get_sanitized_dialogs(self) -> list[dict[str, object]]:
                if not self.popup_open:
                    return []
                return [redact_dialog_summary(self.dialog, ui_map=ui_map)]

            def dismiss_non_trading_dialog(
                self,
                *,
                hwnd: int,
                method: str,
                button_text: str,
                reason: str,
                suggested_rule: str,
            ) -> dict[str, object]:
                del reason, suggested_rule
                ok, code, msg = evaluate_safe_non_trading_dismiss(
                    self.dialog,
                    rules=ui_map.popup_rules,
                    method=method,
                    button_text=button_text or None,
                )
                if not ok:
                    return {"ok": False, "dismissed": False, "code": code, "message": msg}
                self.popup_open = False
                return {
                    "ok": True,
                    "dismissed": True,
                    "hwnd": hwnd,
                    "dialog": redact_dialog_summary(self.dialog, ui_map=ui_map),
                    "message": "已安全关闭",
                }

            def trigger_reconcile_now(self):
                return {"ok": True}

            def refresh_account_snapshot(self):
                return {"ok": True}

            def restart_ctp_worker(self):
                return {"ok": True}

            def run_wh6_recovery_step(self):
                return {"ok": True}

            def restart_wh6_terminal(self, reason: str):
                return {"ok": True, "reason": reason}

            def request_workbench_restart(self, reason: str):
                return {"ok": True, "reason": reason}

            def request_workbench_shutdown(self, reason: str):
                return {"ok": True, "reason": reason}

            def notify_operator(self, severity: str, summary: str, advice: str):
                return {"ok": True}

        class _Client:
            def __init__(self, responses):
                self._responses = list(responses)

            def chat_with_tools(self, messages, tools, *, timeout=None, model=None):
                del messages, tools, timeout, model
                return self._responses.pop(0)

        with tempfile.TemporaryDirectory() as tmp:
            local_dir = Path(tmp)

            # 1) active_safe rejects dismiss_non_trading_dialog
            host_safe = _PopupHost()
            cfg_safe = AISupervisorConfig.parse(mode="active_safe", api_key="sk-safe1234567890abcdef")
            sup_safe = AISupervisor(
                config=cfg_safe,
                host=host_safe,
                local_dir=local_dir,
                client=_Client(
                    [
                        LLMResponse(
                            content="尝试关弹窗",
                            tool_calls=(
                                LLMToolCall(
                                    "c1",
                                    "dismiss_non_trading_dialog",
                                    {
                                        "hwnd": 9001,
                                        "method": "click_button",
                                        "button_text": "我知道了",
                                        "reason": "维护公告",
                                    },
                                ),
                            ),
                        ),
                        LLMResponse(content="[TRIAGE:NEEDS_OPERATOR] 安全模式不允许自动关未知弹窗。"),
                    ]
                ),
            )
            out_safe = sup_safe.diagnose_once(trigger_reason="POPUP_TEST")
            self.assertEqual(out_safe.actions[0]["result"]["code"], "E_REQUIRES_FULL_AUTONOMY")
            self.assertTrue(host_safe.popup_open)

            # 2) active_full blocks trading action button "买入", then allows "我知道了", resolves health, and writes rule draft
            host_full = _PopupHost()
            cfg_full = AISupervisorConfig.parse(mode="active_full", api_key="sk-full1234567890abcdef")
            sup_full = AISupervisor(
                config=cfg_full,
                host=host_full,
                local_dir=local_dir,
                client=_Client(
                    [
                        LLMResponse(
                            content="先尝试不安全交易按钮，再使用合适按钮",
                            tool_calls=(
                                LLMToolCall(
                                    "c_bad",
                                    "dismiss_non_trading_dialog",
                                    {"hwnd": 9001, "method": "click_button", "button_text": "买入", "reason": "bad"},
                                ),
                                LLMToolCall(
                                    "c_ok",
                                    "dismiss_non_trading_dialog",
                                    {
                                        "hwnd": 9001,
                                        "method": "click_button",
                                        "button_text": "我知道了",
                                        "reason": "周末维护公告",
                                        "suggested_rule": "weekend_maintenance_notice",
                                    },
                                ),
                            ),
                        ),
                        LLMResponse(content="[TRIAGE:SELF_HEALED] 已关闭维护公告弹窗并验证恢复。"),
                    ]
                ),
            )
            out_full = sup_full.diagnose_once(trigger_reason="POPUP_TEST")
            self.assertTrue(out_full.ok)
            self.assertEqual(out_full.actions[0]["result"]["code"], "E_DIALOG_BUTTON_NOT_ALLOWED")
            self.assertTrue(out_full.actions[1]["result"]["ok"])
            self.assertFalse(host_full.popup_open)
            self.assertTrue(out_full.verified_resolved)
            self.assertEqual(out_full.triage, TRIAGE_SELF_HEALED)

            sug_file = local_dir / "ai_popup_suggestions.jsonl"
            self.assertTrue(sug_file.is_file())
            sug = json.loads(sug_file.read_text(encoding="utf-8").splitlines()[-1])
            self.assertEqual(sug["suggested_rule_name"], "weekend_maintenance_notice")
            self.assertEqual(sug["dismiss_button"], "我知道了")


class M2BridgeAntiToctouTests(unittest.TestCase):
    def test_bridge_dismiss_live_reread_blocks_swapped_trading_dialog(self) -> None:
        """Simulate TOCTOU race: HWND 7777 becomes an order confirm dialog right before dismissal."""
        from bridges.wh6.bridge import WH6Bridge
        from bridges.wh6.rpa_actor import WH6UiActor

        class _FakeWatchdog:
            def mark_operation_start(self, *args, **kwargs):
                return None

            def mark_operation_end(self, *args, **kwargs):
                return None

        class _FakeRecovery:
            def __init__(self) -> None:
                self.pid = 4242
                self.ui_map = load_ui_map()
                self.dismiss_called = False
                self.live_dialogs = [
                    DialogObservation(
                        hwnd=7777,
                        title="下单确认",
                        class_name="#32770",
                        body_texts=("合约 rb2610 买开 1 手 价格 3500",),
                        buttons={"确定": 1, "取消": 2},
                        is_modal_blocking=True,
                    )
                ]

            def _collect_dialogs(self, pid):
                del pid
                return list(self.live_dialogs)

            def _dismiss_dialog(self, dlg, btn):
                del dlg, btn
                self.dismiss_called = True
                return True

        bridge = WH6Bridge.__new__(WH6Bridge)
        bridge.pid = 4242
        bridge._lock_wait_timeout = 2.0
        bridge._watchdog = _FakeWatchdog()
        bridge._recovery = _FakeRecovery()
        bridge._actor = WH6UiActor(ui_lock=threading.Lock(), thread_name="test-m2-toctou")
        try:
            res = bridge.dismiss_non_trading_dialog_safe(7777, method="click_button", button_text="取消")
            self.assertFalse(res["ok"])
            self.assertFalse(res["dismissed"])
            self.assertEqual(res["code"], "E_DIALOG_FORBIDDEN")
            self.assertFalse(bridge._recovery.dismiss_called)
        finally:
            bridge._actor.stop(timeout=1.0)

    def test_bridge_inspect_wh6_environment_uses_valid_attributes(self) -> None:
        from unittest.mock import patch

        from bridges.wh6.bridge import WH6Bridge

        bridge = WH6Bridge(exe_path="", dry_run=True, auto_relaunch_enabled=False)
        try:
            with (
                patch("bridges.wh6.guard._find_wh6_pids", return_value=[]),
                patch("bridges.wh6.launcher.discover_wh6_exe_paths", return_value=[]),
            ):
                env = bridge.inspect_wh6_environment()
                self.assertTrue(env["ok"])
                self.assertEqual(env["process_count"], 0)
                self.assertFalse(env["configured_exe_set"])
                self.assertEqual(env["blocking_dialogs"], [])
                self.assertEqual(env["backup_versions"], [])
        finally:
            bridge.disconnect(timeout=1.0)

    def test_bridge_inspect_wh6_environment_reports_ppid_small_window_and_backup_versions(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import patch

        from bridges.wh6.bridge import WH6Bridge

        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "mytrader_wh.exe"
            exe.write_bytes(b"MZ")
            (Path(tmp) / "Update" / "6.8.964").mkdir(parents=True)
            bridge = WH6Bridge(exe_path=str(exe), dry_run=True, auto_relaunch_enabled=False)
            try:
                fake_proc = SimpleNamespace(
                    is_running=lambda: True,
                    exe=lambda: str(exe),
                    ppid=lambda: 16700,
                )
                fake_probe = SimpleNamespace(
                    simulation_verified=True,
                    account_logged_in=True,
                    account_window_open=True,
                    account_window_minimized=False,
                    login_dialog_open=False,
                    wh6_version="6.8.977",
                    main_hwnd=0,
                )
                with (
                    patch("bridges.wh6.guard._find_wh6_pids", return_value=[3124]),
                    patch("psutil.Process", return_value=fake_proc),
                    patch("bridges.wh6.guard.inspect_wh6_account_connection", return_value=fake_probe),
                    patch("bridges.wh6.window.find_order_small_windows", return_value=[7701]),
                    patch("bridges.wh6.launcher.discover_wh6_exe_paths", return_value=[exe]),
                ):
                    env = bridge.inspect_wh6_environment()
                self.assertTrue(env["ok"])
                self.assertEqual(env["backup_versions"], ["6.8.964"])
                self.assertEqual(env["process_count"], 1)
                proc_entry = env["processes"][0]
                self.assertEqual(proc_entry["ppid"], 16700)
                self.assertTrue(proc_entry["order_small_window_open"])
                self.assertEqual(proc_entry["order_small_window_count"], 1)
            finally:
                bridge.disconnect(timeout=1.0)

    def test_inspect_wh6_crash_events_parses_and_sanitizes(self) -> None:
        from workbench.services.ai_supervisor.observers import inspect_wh6_crash_events
        from workbench.services.ai_supervisor.protocol import READ_ONLY_TOOLS

        self.assertIn("inspect_wh6_crash_events", READ_ONLY_TOOLS)
        sample_json = json.dumps(
            [
                {
                    "time": "2026-12-30T09:41:23",
                    "app": "mytrader_wh.exe",
                    "fault_module": "ntdll.dll",
                    "exception_code": "0xc0000374",
                    "fault_offset": "0x0000000000112f75",
                    "pid_hex": "0xd2c",
                }
            ]
        )
        res = inspect_wh6_crash_events(lookback_hours=12, limit=5, runner=lambda _ps: sample_json)
        self.assertTrue(res["ok"])
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["events"][0]["exception_code"], "0xc0000374")
        self.assertEqual(res["events"][0]["fault_module"], "ntdll.dll")

        empty = inspect_wh6_crash_events(runner=lambda _ps: "")
        self.assertTrue(empty["ok"])
        self.assertEqual(empty["events"], [])

    def test_supervisor_normalizes_hwnd_suppresses_terminal_triage_and_caches_readonly_calls(self) -> None:
        from workbench.services.ai_supervisor.client import LLMResponse, LLMToolCall
        from workbench.services.ai_supervisor.config import AISupervisorConfig
        from workbench.services.ai_supervisor.protocol import (
            TRIAGE_NEEDS_CODE_FIX,
            SupervisorEvent,
        )
        from workbench.services.ai_supervisor.supervisor import AISupervisor, _compute_incident_fingerprint

        health = {
            "blocking_popup_detected": True,
            "phase": "DEGRADED_POPUP",
            "feed_state": "RUNNING",
            "operation_timed_out": False,
            "auth_blocked": False,
            "engine_crashed": False,
            "read_degraded": False,
        }
        fp1 = _compute_incident_fingerprint("EVENT:BLOCKING_POPUP:{'hwnd': 134414, 'title': ''}", [], health)
        fp2 = _compute_incident_fingerprint("EVENT:BLOCKING_POPUP:{'hwnd': 395592, 'title': ''}", [], health)
        self.assertEqual(fp1, fp2)

        ev1 = SupervisorEvent("BLOCKING_POPUP", "未知弹窗 {'hwnd': 134414}")
        ev2 = SupervisorEvent("BLOCKING_POPUP", "未知弹窗 {'hwnd': 395592}")
        self.assertEqual(AISupervisor._event_dedup_key(ev1), AISupervisor._event_dedup_key(ev2))

        class _FakeClient:
            def __init__(self) -> None:
                self.calls = 0

            def chat_with_tools(self, _messages, _tools, *, timeout=10.0, model=None):
                del timeout, model
                self.calls += 1
                if self.calls == 1:
                    return LLMResponse(
                        content="",
                        tool_calls=(
                            LLMToolCall(
                                call_id="c1", name="lookup_troubleshooting_guide", arguments={"topic": "popup"}
                            ),
                            LLMToolCall(
                                call_id="c2", name="lookup_troubleshooting_guide", arguments={"topic": "popup"}
                            ),
                        ),
                    )
                return LLMResponse(content="[TRIAGE:NEEDS_CODE_FIX]\n需要补充识别规则", tool_calls=())

        class _LocalHost:
            def __init__(self, h: dict[str, object]) -> None:
                self._health = h

            def is_update_in_progress(self) -> bool:
                return False

            def is_shutting_down(self) -> bool:
                return False

            def is_write_send_in_flight(self) -> bool:
                return False

            def get_sanitized_health(self) -> dict[str, object]:
                return dict(self._health)

            def get_sanitized_dialogs(self) -> list[dict[str, object]]:
                return []

        host = _LocalHost(dict(health))
        client = _FakeClient()
        clock = [1000.0]
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AISupervisorConfig(mode="active_full", api_key="sk-test", max_steps_per_incident=4)
            sup = AISupervisor(
                config=cfg,
                host=host,
                local_dir=Path(tmp),
                client=client,
                monotonic=lambda: clock[0],
            )
            out1 = sup.diagnose_once(trigger_reason="检测到持续阻断弹窗", respect_suppression=True)
            self.assertEqual(out1.triage, TRIAGE_NEEDS_CODE_FIX)
            self.assertTrue(out1.actions[1]["result"].get("cached_in_turn"))
            incidents_after_first = sup.get_daily_usage()["incidents"]
            llm_calls_after_first = client.calls

            # Auto-triggered repeat with same fingerprint within 30 min is suppressed without consuming budget or LLM calls.
            clock[0] = 1120.0
            out2 = sup.diagnose_once(trigger_reason="检测到持续阻断弹窗", respect_suppression=True)
            self.assertEqual(out2.triage, TRIAGE_NEEDS_CODE_FIX)
            self.assertEqual(sup.get_daily_usage()["incidents"], incidents_after_first)
            self.assertEqual(client.calls, llm_calls_after_first)

            # Manual user request is never suppressed.
            out3 = sup.diagnose_once(
                trigger_reason="MANUAL",
                user_question="请再帮我分析一下",
                respect_suppression=True,
            )
            self.assertTrue(out3.ok)
            self.assertGreater(client.calls, llm_calls_after_first)

    def test_two_step_prompt_mode_aware_sop_and_narrow_small_window_tool(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import patch

        from bridges.wh6.bridge import WH6Bridge
        from workbench.app import _WorkbenchRemediationHost
        from workbench.services.ai_supervisor.config import AISupervisorConfig
        from workbench.services.ai_supervisor.guardrails import RemediationGuardrails
        from workbench.services.ai_supervisor.protocol import FULL_AUTONOMY_TOOLS
        from workbench.services.ai_supervisor.runbook import build_dynamic_sop_card
        from workbench.services.ai_supervisor.supervisor import _SYSTEM_PROMPT

        # System prompt must include the two-step self-check, unattended priority, and refined E203/E204/E501/E205 rules
        self.assertIn("这是否需要自愈处理", _SYSTEM_PROMPT)
        self.assertIn("是否有权限和对应接口处理", _SYSTEM_PROMPT)
        self.assertIn("无人值守连续运行", _SYSTEM_PROMPT)
        self.assertIn("repair_wh6_exe_path", _SYSTEM_PROMPT)
        self.assertIn("cleanup_stale_local_artifacts", _SYSTEM_PROMPT)
        self.assertIn("close_order_small_windows", _SYSTEM_PROMPT)
        self.assertIn("E205", _SYSTEM_PROMPT)

        # SOP card adapts to mode
        diag_card = build_dynamic_sop_card(
            "弹窗阻塞", {"blocking_popup_detected": True}, ["E210"], mode="diagnose_only"
        )
        self.assertIn("diagnose_only", diag_card)
        safe_card = build_dynamic_sop_card("弹窗阻塞", {"blocking_popup_detected": True}, ["E210"], mode="active_safe")
        self.assertIn("active_full", safe_card)
        self.assertIn("close_order_small_windows", safe_card)
        full_card = build_dynamic_sop_card("弹窗阻塞", {"blocking_popup_detected": True}, ["E210"], mode="active_full")
        self.assertNotIn("【权限约束】", full_card)

        # close_order_small_windows requires active_full
        self.assertIn("close_order_small_windows", FULL_AUTONOMY_TOOLS)
        with tempfile.TemporaryDirectory() as tmp:
            gr = RemediationGuardrails(Path(tmp) / "state.json", AISupervisorConfig(mode="active_safe", api_key="k"))

            class _DummyHost:
                def is_shutting_down(self) -> bool:
                    return False

                def is_update_in_progress(self) -> bool:
                    return False

                def is_write_send_in_flight(self) -> bool:
                    return False

            dec = gr.evaluate("close_order_small_windows", host=_DummyHost())  # type: ignore[arg-type]
            self.assertFalse(dec.allowed)
            self.assertEqual(dec.code, "E_REQUIRES_FULL_AUTONOMY")

        # Bridge narrow helper closes stray small windows via WM_CLOSE only
        bridge = WH6Bridge(pid=1234, dry_run=True, auto_relaunch_enabled=False, auto_start_watchdog=False)
        try:
            seq = [[7701], []]
            with (
                patch(
                    "bridges.wh6.window.find_order_small_windows",
                    side_effect=lambda _pid: seq.pop(0) if seq else [],
                ),
                patch("bridges.wh6.window.close_order_small_windows", return_value=1),
            ):
                res = bridge.close_order_small_windows_safe()
            self.assertTrue(res["ok"])
            self.assertEqual(res["closed_count"], 1)
            self.assertEqual(res["remaining_count"], 0)
        finally:
            bridge.disconnect(timeout=1.0)

        # Host blocks unauthorized cold relaunch when strategy is not running and no process is bound
        fake_wb = SimpleNamespace(
            _bridge=SimpleNamespace(launch_and_login=lambda: None, pid=None, auto_relaunch_enabled=False),
            _engine_ctrl=SimpleNamespace(is_running=lambda: False),
            _is_write_send_in_flight=lambda: False,
        )
        host_adapter = _WorkbenchRemediationHost(fake_wb)
        denied = host_adapter.restart_wh6_terminal("test")
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["code"], "E_AUTO_RELAUNCH_DISABLED")

        # E205 unattended recovery: resets launch_exhausted iff not auth_blocked
        events_reset: list[str] = []
        fake_wb_e205 = SimpleNamespace(
            _bridge=SimpleNamespace(
                launch_and_login=lambda: events_reset.append("launch") or SimpleNamespace(connected=True, message="OK"),
                pid=1234,
                auto_relaunch_enabled=True,
                get_watchdog_status=lambda: {"launch_exhausted": True, "auth_blocked": False},
                reset_launch_exhaustion=lambda: events_reset.append("reset"),
            ),
            _engine_ctrl=SimpleNamespace(is_running=lambda: True),
            _is_write_send_in_flight=lambda: False,
            _run_on_main_thread=lambda _fn, timeout=2.0: {"ok": True},
            _account_service=SimpleNamespace(
                fetch_snapshot=lambda **_kw: SimpleNamespace(ok=False, skipped=True, snapshot=None, error="skip")
            ),
        )
        host_e205 = _WorkbenchRemediationHost(fake_wb_e205)
        res_e205 = host_e205.restart_wh6_terminal("E205 recover")
        self.assertTrue(res_e205["ok"])
        self.assertEqual(events_reset, ["reset", "launch"])

        events_auth: list[str] = []
        fake_wb_auth = SimpleNamespace(
            _bridge=SimpleNamespace(
                launch_and_login=lambda: (
                    events_auth.append("launch") or SimpleNamespace(connected=False, message="blocked")
                ),
                pid=1234,
                auto_relaunch_enabled=True,
                get_watchdog_status=lambda: {"launch_exhausted": True, "auth_blocked": True},
                reset_launch_exhaustion=lambda: events_auth.append("reset"),
            ),
            _engine_ctrl=SimpleNamespace(is_running=lambda: True),
            _is_write_send_in_flight=lambda: False,
            _run_on_main_thread=lambda _fn, timeout=2.0: {"ok": True},
        )
        host_auth = _WorkbenchRemediationHost(fake_wb_auth)
        host_auth.restart_wh6_terminal("auth blocked")
        self.assertEqual(events_auth, ["launch"])


if __name__ == "__main__":
    unittest.main()
